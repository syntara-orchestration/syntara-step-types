"""Integration tests for the script step container via gRPC."""

from __future__ import annotations

import concurrent.futures
import json
import time
from pathlib import Path

import grpc
import pytest
from syntara_plugin.runtime.protocol import container_pb2, container_pb2_grpc

from tests.integration.helpers import execute_events, execute_output
from tests.integration.service_types import ImageServices

pytestmark = pytest.mark.integration

# Wrapper keys stay on the SDK ContainerResult envelope; they must never leak
# into the business output object AO projects into ${node_id.*} namespaces.
_WRAPPER_KEYS = ("statusCode", "statusMessage", "errorResult")


def _assert_business_output(result: dict) -> None:
    """Assert the frozen script output fields (compatibility-matrix output freeze)."""
    assert isinstance(result["return_code"], int)
    assert isinstance(result["stdout"], str)
    assert isinstance(result["stderr"], str)
    for key in _WRAPPER_KEYS:
        assert key not in result, f"wrapper key {key!r} leaked into business output"


_PYTHON_STEP_REVISION_ID = "syntara.script-python.script-python"
_BASH_STEP_REVISION_ID = "syntara.script-bash.script-bash"
_RUNTIME_ABI = "syntara.container/v1alpha2"


def _execute(
    stub: container_pb2_grpc.ContainerServiceStub,
    *,
    step_revision_id: str,
    code: str,
    environment: dict[str, str] | None = None,
    invocation_id: str = "test-001",
) -> dict:
    request = container_pb2.ExecuteRequest(
        invocation_id=invocation_id,
        step_revision_id=step_revision_id,
        runtime_abi=_RUNTIME_ABI,
        inputs_json=json.dumps({"code": code, "environment": environment or {}}).encode(),
        runtime_context_json=b"{}",
        timeout_seconds=30,
    )
    return execute_output(stub, request, timeout=35)


def test_python_health_check(python_script_stub: container_pb2_grpc.ContainerServiceStub) -> None:
    response = python_script_stub.Health(container_pb2.HealthRequest())
    assert response.ready
    assert _PYTHON_STEP_REVISION_ID in list(response.step_revision_ids)
    assert {component.name for component in response.runtime_components} == {"python"}


def test_bash_health_check(bash_script_stub: container_pb2_grpc.ContainerServiceStub) -> None:
    response = bash_script_stub.Health(container_pb2.HealthRequest())
    assert response.ready
    assert _BASH_STEP_REVISION_ID in list(response.step_revision_ids)
    assert {component.name for component in response.runtime_components} == {"python", "bash"}


def test_python_print(python_script_stub: container_pb2_grpc.ContainerServiceStub) -> None:
    result = _execute(
        python_script_stub,
        step_revision_id=_PYTHON_STEP_REVISION_ID,
        code='print("hello from python")',
    )
    assert result["return_code"] == 0
    assert "hello from python" in result["stdout"]
    _assert_business_output(result)


def test_bash_echo(bash_script_stub: container_pb2_grpc.ContainerServiceStub) -> None:
    result = _execute(
        bash_script_stub,
        step_revision_id=_BASH_STEP_REVISION_ID,
        code='echo "hello from bash"',
    )
    assert result["return_code"] == 0
    assert "hello from bash" in result["stdout"]
    assert "stdout_json" not in result
    _assert_business_output(result)


def test_environment_variables(python_script_stub: container_pb2_grpc.ContainerServiceStub) -> None:
    result = _execute(
        python_script_stub,
        step_revision_id=_PYTHON_STEP_REVISION_ID,
        code="import os; print(os.environ['MY_VAR'])",
        environment={"MY_VAR": "hello-env"},
    )
    assert result["return_code"] == 0
    assert "hello-env" in result["stdout"]


def test_bash_environment_variables(
    bash_script_stub: container_pb2_grpc.ContainerServiceStub,
) -> None:
    result = _execute(
        bash_script_stub,
        step_revision_id=_BASH_STEP_REVISION_ID,
        code='printf "%s" "$MY_VAR"',
        environment={"MY_VAR": "hello-env"},
    )
    assert result["return_code"] == 0
    assert result["stdout"] == "hello-env"


def test_json_output_parsing(python_script_stub: container_pb2_grpc.ContainerServiceStub) -> None:
    result = _execute(
        python_script_stub,
        step_revision_id=_PYTHON_STEP_REVISION_ID,
        code='import json; print(json.dumps({"status": "ok", "value": 42}))',
    )
    assert result["return_code"] == 0
    assert result["stdout_json"] == {"status": "ok", "value": 42}


def test_script_failure_handling(
    python_script_stub: container_pb2_grpc.ContainerServiceStub,
) -> None:
    request = container_pb2.ExecuteRequest(
        invocation_id="test-fail-001",
        step_revision_id=_PYTHON_STEP_REVISION_ID,
        runtime_abi=_RUNTIME_ABI,
        inputs_json=json.dumps({"code": "raise SystemExit(1)", "environment": {}}).encode(),
        runtime_context_json=b"{}",
        timeout_seconds=30,
    )
    for event in execute_events(python_script_stub, request, timeout=35):
        if event.HasField("result"):
            assert event.result.status_code != 0
            error = json.loads(event.result.error_result_json)
            assert error["code"] == "BUSINESS_RULE_FAILED"
            assert error["category"] == "business"
            assert not error["retryable"]
            return
        if event.HasField("failure"):
            pytest.fail(f"Expected an error result, got runtime failure: {event.failure.code}")
    pytest.fail("Execute stream closed without an error result")


def test_script_timeout_uses_transport_failure_code(
    python_script_stub: container_pb2_grpc.ContainerServiceStub,
) -> None:
    request = container_pb2.ExecuteRequest(
        invocation_id="test-timeout-001",
        step_revision_id=_PYTHON_STEP_REVISION_ID,
        runtime_abi=_RUNTIME_ABI,
        inputs_json=json.dumps({"code": "import time; time.sleep(30)"}).encode(),
        runtime_context_json=b"{}",
        timeout_seconds=1,
    )
    events = list(execute_events(python_script_stub, request, timeout=5))
    failures = [event.failure for event in events if event.HasField("failure")]

    assert len(failures) == 1
    assert failures[0].code == "TIMEOUT"
    assert failures[0].retryable


def test_script_cancel_uses_transport_failure_code(
    python_script_stub: container_pb2_grpc.ContainerServiceStub,
) -> None:
    invocation_id = "test-cancel-001"
    request = container_pb2.ExecuteRequest(
        invocation_id=invocation_id,
        step_revision_id=_PYTHON_STEP_REVISION_ID,
        runtime_abi=_RUNTIME_ABI,
        inputs_json=json.dumps({"code": "import time; time.sleep(30)"}).encode(),
        runtime_context_json=b"{}",
        timeout_seconds=30,
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        execution = pool.submit(
            lambda: list(execute_events(python_script_stub, request, timeout=35))
        )
        deadline = time.monotonic() + 5
        accepted = False
        while time.monotonic() < deadline:
            response = python_script_stub.Cancel(
                container_pb2.CancelRequest(invocation_id=invocation_id), timeout=1
            )
            if response.accepted:
                accepted = True
                break
            time.sleep(0.05)
        assert accepted, "runtime did not accept cancellation"
        events = execution.result(timeout=5)

    failures = [event.failure for event in events if event.HasField("failure")]
    assert len(failures) == 1
    assert failures[0].code == "CANCELLED"
    assert not failures[0].retryable


def _assert_admission_control_busy_and_control_rpcs(
    stub: container_pb2_grpc.ContainerServiceStub,
    *,
    step_revision_id: str,
    script_code: str,
    invocation_prefix: str,
    readiness_directory: Path,
) -> None:
    """Verify a plugin container enforces its limit and keeps control RPCs available."""
    _HOLD_SECONDS = 60
    _MAX_PERMIT_COUNT = 8
    # A cancellation closes the Execute stream before its worker necessarily
    # finishes stopping the subprocess. Allow one previous cancellation to be
    # releasing its permit while this test fills the remaining capacity.
    _MIN_PERMIT_COUNT = _MAX_PERMIT_COUNT - 1
    _CONTROL_DEADLINE = 2.0

    hold_ids = [f"{invocation_prefix}-admission-hold-{i:03d}" for i in range(_MAX_PERMIT_COUNT + 1)]
    ready_files = {inv_id: readiness_directory / f"{inv_id}.ready" for inv_id in hold_ids}

    def _hold_open(inv_id: str) -> dict[str, object] | str:
        ready_path = f"/tmp/runtime-test/{inv_id}.ready"
        inputs = json.dumps(
            {
                "code": script_code,
                "environment": {"ADMISSION_READY_FILE": ready_path},
            }
        ).encode()
        req = container_pb2.ExecuteRequest(
            invocation_id=inv_id,
            step_revision_id=step_revision_id,
            runtime_abi=_RUNTIME_ABI,
            inputs_json=inputs,
            runtime_context_json=b"{}",
            timeout_seconds=_HOLD_SECONDS + 5,
        )
        try:
            for event in execute_events(stub, req, timeout=_HOLD_SECONDS + 5):
                if event.HasField("result") and event.result.status_code:
                    return json.loads(event.result.error_result_json)
                if event.HasField("failure"):
                    return event.failure.code
        except grpc.RpcError:
            pass
        return "done"

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(hold_ids)) as pool:
        futures: dict[str, concurrent.futures.Future[dict[str, object] | str]] = {}
        admitted_ids: list[str] = []
        rejected_id: str | None = None
        try:
            # Fill capacity one invocation at a time. Launching exactly eight
            # requests at once races with a prior cancellation that may still
            # be releasing its permit.
            for inv_id in hold_ids:
                future = pool.submit(_hold_open, inv_id)
                futures[inv_id] = future
                busy_start = time.monotonic()
                ready_deadline = busy_start + 30
                ready_path = ready_files[inv_id]

                while not ready_path.is_file() and not future.done():
                    assert time.monotonic() < ready_deadline, (
                        f"{inv_id} neither started nor returned an admission error"
                    )
                    time.sleep(0.05)

                if ready_path.is_file():
                    admitted_ids.append(inv_id)
                    continue

                try:
                    outcome = future.result()
                except Exception as exc:  # report worker-side errors with the id
                    outcome = f"{type(exc).__name__}: {exc}"
                assert isinstance(outcome, dict), f"{inv_id} ended before becoming ready: {outcome}"
                assert outcome.get("code") == "RESOURCE_EXHAUSTED", (
                    f"Expected RESOURCE_EXHAUSTED, got {outcome}"
                )
                assert outcome.get("category") == "dependency", (
                    f"Busy rejection had unexpected category: {outcome}"
                )
                assert outcome.get("retryable") is True, (
                    f"Busy rejection must be retryable: {outcome}"
                )
                rejected_id = inv_id
                elapsed = time.monotonic() - busy_start
                assert elapsed < _CONTROL_DEADLINE, (
                    f"Busy rejection took {elapsed:.3f}s — dispatch thread was blocked"
                )
                break

            assert rejected_id is not None, (
                f"Runtime admitted all {len(hold_ids)} executions; expected a busy rejection"
            )
            assert len(admitted_ids) >= _MIN_PERMIT_COUNT, (
                f"Only {len(admitted_ids)} executions were admitted before the busy "
                f"response; expected at least {_MIN_PERMIT_COUNT}"
            )

            # --- Health must respond promptly under full load ---
            health_start = time.monotonic()
            health = stub.Health(container_pb2.HealthRequest(), timeout=_CONTROL_DEADLINE)
            health_elapsed = time.monotonic() - health_start
            assert health.ready, "Health returned not-ready under load"
            assert health_elapsed < _CONTROL_DEADLINE, (
                f"Health took {health_elapsed:.3f}s under full load — dispatch thread was blocked"
            )

            # --- Cancel must be accepted promptly for an in-flight invocation ---
            cancel_start = time.monotonic()
            response = stub.Cancel(
                container_pb2.CancelRequest(invocation_id=admitted_ids[0]),
                timeout=_CONTROL_DEADLINE,
            )
            assert response.accepted, "Cancel was not accepted for an in-flight invocation"
            cancel_elapsed = time.monotonic() - cancel_start
            assert cancel_elapsed < _CONTROL_DEADLINE, (
                f"Cancel took {cancel_elapsed:.3f}s — dispatch thread was blocked"
            )
        finally:
            for inv_id in futures:
                try:
                    stub.Cancel(
                        container_pb2.CancelRequest(invocation_id=inv_id),
                        timeout=1.0,
                    )
                except grpc.RpcError:
                    pass
            concurrent.futures.wait(futures.values(), timeout=10)


def test_python_admission_control_busy_and_control_rpcs(
    python_script_stub: container_pb2_grpc.ContainerServiceStub,
    image_services: ImageServices,
) -> None:
    _assert_admission_control_busy_and_control_rpcs(
        python_script_stub,
        step_revision_id=_PYTHON_STEP_REVISION_ID,
        script_code=(
            "import os, time; open(os.environ['ADMISSION_READY_FILE'], 'w').close(); time.sleep(60)"
        ),
        invocation_prefix="python",
        readiness_directory=image_services.runtime_state_directory,
    )


def test_bash_admission_control_busy_and_control_rpcs(
    bash_script_stub: container_pb2_grpc.ContainerServiceStub,
    image_services: ImageServices,
) -> None:
    _assert_admission_control_busy_and_control_rpcs(
        bash_script_stub,
        step_revision_id=_BASH_STEP_REVISION_ID,
        script_code=': > "$ADMISSION_READY_FILE"; sleep 60',
        invocation_prefix="bash",
        readiness_directory=image_services.runtime_state_directory,
    )
