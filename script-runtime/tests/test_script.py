"""Tests for the Python and Bash script plugin steps."""

import pytest
from syntara_node_script import BashScriptStep, PythonScriptStep, ScriptInput
from syntara_plugin.runtime import ErrorCode, ExecutionContext, StepFailure


@pytest.fixture
def python_step() -> PythonScriptStep:
    return PythonScriptStep()


@pytest.fixture
def bash_step() -> BashScriptStep:
    return BashScriptStep()


@pytest.fixture
def context() -> ExecutionContext:
    return ExecutionContext(invocation_id="test-invocation-1")


def test_python_print(python_step: PythonScriptStep, context: ExecutionContext) -> None:
    output = python_step.run(ScriptInput(code='print("hello")'), context)
    assert output.return_code == 0
    assert output.stdout == "hello\n"


def test_bash_printf(bash_step: BashScriptStep, context: ExecutionContext) -> None:
    output = bash_step.run(ScriptInput(code="printf hello"), context)
    assert output.return_code == 0
    assert output.stdout == "hello"
    assert "stdout_json" not in output.model_dump()


def test_python_json_output(python_step: PythonScriptStep, context: ExecutionContext) -> None:
    output = python_step.run(
        ScriptInput(code='import json; print(json.dumps({"x": 1}))'),
        context,
    )
    assert output.return_code == 0
    assert output.stdout_json == {"x": 1}


def test_nonzero_exit_raises(bash_step: BashScriptStep, context: ExecutionContext) -> None:
    inputs = ScriptInput(code="exit 3")
    with pytest.raises(StepFailure) as exc_info:
        bash_step.run(inputs, context)
    assert exc_info.value.code == ErrorCode.BUSINESS_RULE_FAILED.value
    assert not exc_info.value.retryable


def test_environment_variables(bash_step: BashScriptStep, context: ExecutionContext) -> None:
    output = bash_step.run(
        ScriptInput(code="printf $HELLO", environment={"HELLO": "world"}),
        context,
    )
    assert output.stdout == "world"


def test_python_stderr(python_step: PythonScriptStep, context: ExecutionContext) -> None:
    output = python_step.run(
        ScriptInput(code='import sys; sys.stderr.write("err\\n")'),
        context,
    )
    assert output.return_code == 0
    assert "err" in output.stderr


def test_bash_stderr_on_error(bash_step: BashScriptStep, context: ExecutionContext) -> None:
    inputs = ScriptInput(code="echo oops >&2; exit 1")
    with pytest.raises(StepFailure) as exc_info:
        bash_step.run(inputs, context)
    assert exc_info.value.code == ErrorCode.BUSINESS_RULE_FAILED.value
    assert "1" in exc_info.value.error_message


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        ("timeout", ErrorCode.TIMEOUT_EXCEEDED.value),
        ("cancelled", ErrorCode.CANCELLED.value),
    ],
)
def test_timeout_and_cancel_errors_use_structured_codes(
    python_step: PythonScriptStep,
    context: ExecutionContext,
    error: str,
    expected_code: str,
) -> None:
    from unittest.mock import AsyncMock, patch

    from syntara_node_script.executor import ScriptCancelledError, ScriptTimeoutError

    exception = ScriptTimeoutError() if error == "timeout" else ScriptCancelledError()
    with patch("syntara_node_script.run_script_async", new_callable=AsyncMock) as run_script:
        run_script.side_effect = exception
        with pytest.raises(StepFailure) as exc_info:
            python_step.run(ScriptInput(code="pass"), context)

    assert exc_info.value.code == expected_code


def test_python_integer_outside_canonical_range_stays_in_raw_stdout(
    python_step: PythonScriptStep, context: ExecutionContext
) -> None:
    raw_json = '{"id":1152921504606846977,"empty":null}'
    output = python_step.run(
        ScriptInput(code=f"print('{raw_json}')"),
        context,
    )
    assert output.stdout == raw_json + "\n"
    assert output.stdout_json is None


def test_script_language_is_fixed_by_plugin() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ScriptInput(code="printf hello", language="bash")


@pytest.mark.parametrize("limit", [0, 2_097_153, 1_073_741_824])
def test_capture_limits_rejected_by_model_and_installed_manifest(limit, context):
    from pathlib import Path
    from unittest.mock import patch

    import yaml
    from jsonschema import Draft202012Validator
    from pydantic import ValidationError
    from syntara_node_script.python import STEP_IDENTITY, create_bindings
    from syntara_plugin.runtime import StepExecutor

    raw = {"code": 'print("unused")', "max_output_bytes": limit}
    with pytest.raises(ValidationError):
        ScriptInput(**raw)
    manifest_path = Path(__file__).resolve().parents[2] / "script-python" / "manifest.yaml"
    schema = yaml.safe_load(manifest_path.read_text())["spec"]["input"]["value"]
    assert list(Draft202012Validator(schema).iter_errors(raw))
    binding = create_bindings(manifest_path).binding(STEP_IDENTITY)
    with patch("asyncio.create_subprocess_exec") as spawn:
        result = StepExecutor(binding).execute(raw, context)
    assert result.error.code == "INVALID_INPUT"
    spawn.assert_not_called()


@pytest.mark.parametrize("limit", [1, 2_097_152])
def test_capture_boundaries_are_accepted(limit, context):
    from pathlib import Path

    from syntara_node_script.bash import STEP_IDENTITY, create_bindings
    from syntara_plugin.runtime import StepExecutor

    raw = {"code": "printf x", "max_output_bytes": limit}
    assert ScriptInput(**raw).max_output_bytes == limit
    manifest_path = Path(__file__).resolve().parents[2] / "script-bash" / "manifest.yaml"
    binding = create_bindings(manifest_path).binding(STEP_IDENTITY)
    result = StepExecutor(binding).execute(raw, context)
    assert result.status == 0
    assert result.output["stdout"] == "x"


@pytest.mark.parametrize("limit", [0, 2_097_153])
async def test_direct_executor_cannot_bypass_capture_ceiling(limit):
    import sys
    from unittest.mock import AsyncMock, patch

    from syntara_node_script.executor import _execute_script_common

    with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
        with pytest.raises(ValueError, match="max_output_bytes must be between"):
            await _execute_script_common([sys.executable, "-c", "print(1)"], max_output_bytes=limit)
    spawn.assert_not_called()


async def test_output_is_truncated_at_server_capture_ceiling():
    import sys

    from syntara_node_script.executor import MAX_CAPTURE_BYTES, _execute_script_common

    result = await _execute_script_common(
        [sys.executable, "-c", f"import sys; sys.stdout.write('x' * {MAX_CAPTURE_BYTES + 65536})"],
        max_output_bytes=MAX_CAPTURE_BYTES,
        timeout_seconds=5,
    )
    assert len(result["stdout"].encode()) == MAX_CAPTURE_BYTES
    assert "Output truncated" in result["stderr"]


async def test_serialized_result_limit_truncates_output():
    from syntara_node_script.executor import (
        MAX_CAPTURE_BYTES,
        MAX_SERIALIZED_RESULT_BYTES,
        run_script_async,
    )
    from syntara_plugin.contracts import canonical_json_bytes

    result = await run_script_async(
        "python", f"print('x' * {MAX_CAPTURE_BYTES})", {}, max_output_bytes=MAX_CAPTURE_BYTES
    )
    assert len(canonical_json_bytes(result)) <= MAX_SERIALIZED_RESULT_BYTES
    assert "combined serialized result exceeded" in result["stderr"]


@pytest.mark.parametrize(
    ("step", "code"),
    [
        (BashScriptStep(), "echo before; echo problem >&2; exit 7"),
        (
            PythonScriptStep(),
            'import sys; print("before"); print("problem", file=sys.stderr); sys.exit(7)',
        ),
    ],
)
def test_failed_script_preserves_captured_output(step, code, context):
    with pytest.raises(StepFailure) as error:
        step.run(ScriptInput(code=code), context)
    detail = error.value.error_result.model_dump()
    assert detail["return_code"] == 7
    assert detail["stdout"] == "before\n"
    assert detail["stderr"] == "problem\n"
    assert detail["code"] == "BUSINESS_RULE_FAILED"
    assert detail["category"] == "business"
    assert detail["retryable"] is False


@pytest.mark.parametrize(
    "stdout,stderr",
    [
        ("x" * 1100000, ""),
        ("", "y" * 1100000),
        ('"\\\n\x00' * 150000, "é😀" * 150000),
        ("small", "complete"),
    ],
)
def test_error_payload_budget(stdout, stderr):
    from syntara_node_script import MAX_SERIALIZED_ERROR_BYTES, _script_error_result
    from syntara_plugin.contracts import canonical_json_bytes

    fields = dict(
        message="Script exited with code 7",
        code="BUSINESS_RULE_FAILED",
        category="business",
        retryable=False,
        return_code=7,
        stdout=stdout,
        stderr=stderr,
    )
    error = _script_error_result(**fields).model_dump(mode="json")
    assert len(canonical_json_bytes(error)) <= MAX_SERIALIZED_ERROR_BYTES
    assert error["return_code"] == 7
    assert error["retryable"] is False
    if stdout == "small":
        assert error["stdout"] == stdout
        assert error["stderr"] == stderr
    else:
        assert "Output truncated" in error["stderr"]


def test_error_payload_exact_boundary():
    from syntara_node_script import MAX_SERIALIZED_ERROR_BYTES, _script_error_result
    from syntara_plugin.contracts import canonical_json_bytes

    fields = dict(
        message="failure",
        code="BUSINESS_RULE_FAILED",
        category="business",
        retryable=False,
        return_code=7,
        stdout="",
        stderr="",
    )
    overhead = len(canonical_json_bytes(_script_error_result(**fields).model_dump(mode="json")))
    fields["stdout"] = "x" * (MAX_SERIALIZED_ERROR_BYTES - overhead)
    exact = _script_error_result(**fields).model_dump(mode="json")
    assert len(canonical_json_bytes(exact)) == MAX_SERIALIZED_ERROR_BYTES
    assert exact["stderr"] == ""
    fields["stdout"] += "x"
    over = _script_error_result(**fields).model_dump(mode="json")
    assert len(canonical_json_bytes(over)) <= MAX_SERIALIZED_ERROR_BYTES
    assert "Output truncated" in over["stderr"]
