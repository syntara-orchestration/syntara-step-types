"""Preserve failed script logs through the actual language-specific SDK bindings."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import grpc
import pytest
from syntara_node_script import bash, python
from syntara_plugin.runtime import add_container_runtime_service, step_registry_from_bindings
from syntara_plugin.runtime.abi import CONTAINER_ABI
from syntara_plugin.runtime.protocol import container_pb2 as pb
from syntara_plugin.runtime.protocol import container_pb2_grpc as rpc


@pytest.mark.parametrize(
    ("module", "plugin", "code", "exit_code"),
    [
        (bash, "script-bash", "echo before; echo problem >&2; exit 7", 7),
        (bash, "script-bash", "echo before; echo problem >&2", 0),
        (
            python,
            "script-python",
            'import sys; print("before"); print("problem", file=sys.stderr); sys.exit(7)',
            7,
        ),
        (
            python,
            "script-python",
            'import sys; print("before"); print("problem", file=sys.stderr)',
            0,
        ),
    ],
)
def test_script_result_preserves_logs_over_grpc(module, plugin, code, exit_code):
    manifest = Path(__file__).resolve().parents[2] / plugin / "manifest.yaml"
    with ThreadPoolExecutor(max_workers=4) as pool:
        server = grpc.server(pool)
        add_container_runtime_service(
            server, step_registry_from_bindings(module.create_bindings(manifest))
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
                stub = rpc.ContainerServiceStub(channel)
                request = pb.ExecuteRequest(
                    invocation_id="failed-script",
                    step_revision_id=module.STEP_IDENTITY,
                    runtime_abi=CONTAINER_ABI,
                    inputs_json=json.dumps({"code": code}).encode(),
                    runtime_context_json=b"{}",
                    timeout_seconds=5,
                )
                messages = stub.Execute(iter([pb.ExecuteClientMessage(start=request)]), timeout=10)
                events = [message.event for message in messages if message.HasField("event")]
                assert not any(event.HasField("failure") for event in events)
                results = [event.result for event in events if event.HasField("result")]
                assert len(results) == 1
                if exit_code == 0:
                    assert results[0].status_code == 0
                    assert not results[0].error_result_json
                    output = json.loads(results[0].output_json)
                    assert output["return_code"] == 0
                    assert output["stdout"] == "before\n"
                    assert output["stderr"].endswith("problem\n")
                    return
                assert results[0].status_code == 1
                error = json.loads(results[0].error_result_json)
                assert error["code"] == "BUSINESS_RULE_FAILED"
                assert error["category"] == "business"
                assert error["retryable"] is False
                assert error["return_code"] == 7
                assert error["stdout"] == "before\n"
                # macOS gRPC can also write fork diagnostics in the child.
                assert error["stderr"].endswith("problem\n")
        finally:
            server.stop(0).wait()


@pytest.mark.parametrize("module,plugin", [(bash, "script-bash"), (python, "script-python")])
def test_large_failure_over_grpc(module, plugin):
    # Reuse the real subprocess and streaming transport assertions below.
    code = (
        "head -c 1500000 /dev/zero | tr '\\000' x; "
        "head -c 1500000 /dev/zero | tr '\\000' y >&2; exit 7"
        if module is bash
        else "import sys; sys.stdout.write('x'*1500000); sys.stderr.write('y'*1500000); sys.exit(7)"
    )
    manifest = Path(__file__).resolve().parents[2] / plugin / "manifest.yaml"
    with ThreadPoolExecutor(max_workers=4) as pool:
        server = grpc.server(pool)
        add_container_runtime_service(
            server, step_registry_from_bindings(module.create_bindings(manifest))
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
                request = pb.ExecuteRequest(
                    invocation_id="large-failure",
                    step_revision_id=module.STEP_IDENTITY,
                    runtime_abi=CONTAINER_ABI,
                    inputs_json=json.dumps({"code": code, "max_output_bytes": 2097152}).encode(),
                    runtime_context_json=b"{}",
                    timeout_seconds=10,
                )
                messages = rpc.ContainerServiceStub(channel).Execute(
                    iter([pb.ExecuteClientMessage(start=request)]), timeout=20
                )
                events = [m.event for m in messages if m.HasField("event")]
                assert not any(e.HasField("failure") for e in events)
                results = [e.result for e in events if e.HasField("result")]
                assert len(results) == 1
                assert results[0].status_code == 1
                assert len(results[0].error_result_json) <= 1048576
                error = json.loads(results[0].error_result_json)
                assert error["code"] == "BUSINESS_RULE_FAILED"
                assert error["return_code"] == 7
                assert error["stdout"].startswith("xxx")
                assert "Output truncated" in error["stderr"]
        finally:
            server.stop(0).wait()
