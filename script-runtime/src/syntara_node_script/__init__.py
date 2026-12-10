"""Script step: runs Python or Bash code in an isolated subprocess."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from syntara_plugin.runtime import (
    ActionStep,
    ErrorCategory,
    ErrorCode,
    ErrorResult,
    ExecutionContext,
    StepFailure,
)

from .executor import (
    DEFAULT_MAX_OUTPUT_BYTES,
    MAX_CAPTURE_BYTES,
    MAX_SERIALIZED_RESULT_BYTES,
    ScriptCancelledError,
    ScriptExecutionError,
    ScriptTimeoutError,
    _fit_serialized_result,
    run_script_async,
)

# Hard admission limit: reserve 2 out of 10 gRPC threads for Cancel and Health RPCs.
# Without this, 10 simultaneous Execute calls starve all control-plane operations.
_EXECUTE_SEMAPHORE = threading.Semaphore(8)


class ScriptInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1)
    environment: dict[str, str] = Field(default_factory=dict)
    max_output_bytes: int = Field(
        default=DEFAULT_MAX_OUTPUT_BYTES,
        gt=0,
        le=MAX_CAPTURE_BYTES,
        description=(
            f"Maximum bytes captured per output stream (1 to {MAX_CAPTURE_BYTES}). "
            "Output exceeding this limit is truncated. "
            f"Defaults to {DEFAULT_MAX_OUTPUT_BYTES} bytes (~270 KB per stream). "
            f"The combined serialized result is limited to {MAX_SERIALIZED_RESULT_BYTES} bytes."
        ),
    )


class ScriptOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    return_code: int
    stdout: str
    stderr: str


class PythonScriptOutput(ScriptOutput):
    stdout_json: Any | None = None


class BashScriptOutput(ScriptOutput):
    pass


class ScriptErrorResult(ErrorResult):
    """A completed subprocess failure with its captured diagnostic output."""

    return_code: int
    stdout: str
    stderr: str


# The SDK error-result budget is smaller than its successful-output budget.
MAX_SERIALIZED_ERROR_BYTES = 1_048_576


def _script_error_result(**fields: Any) -> ScriptErrorResult:
    error = ScriptErrorResult(**fields)
    fitted = _fit_serialized_result(
        error.model_dump(mode="json"),
        byte_limit=MAX_SERIALIZED_ERROR_BYTES,
        notice="\n[Output truncated: combined serialized error exceeded 1048576 byte limit]",
    )
    return ScriptErrorResult(**fitted)


def _run_script[OutputT: ScriptOutput](
    language: Literal["python", "bash"],
    inputs: ScriptInput,
    context: ExecutionContext,
    output_type: type[OutputT],
) -> OutputT:
    if context.cancelled:
        raise StepFailure(
            1,
            "Script execution was cancelled before starting",
            "Script execution was cancelled before starting",
            code=ErrorCode.CANCELLED.value,
            category=ErrorCategory.CANCELLED,
            retryable=False,
        )

    # Reserve enough gRPC workers for Cancel and Health while scripts run.
    if not _EXECUTE_SEMAPHORE.acquire(blocking=False):
        raise StepFailure(
            1,
            "Server busy: too many concurrent executions",
            "Server busy: too many concurrent executions",
            code=ErrorCode.RESOURCE_EXHAUSTED.value,
            category=ErrorCategory.DEPENDENCY,
            retryable=True,
        )
    try:
        result = asyncio.run(
            run_script_async(
                language,
                inputs.code,
                dict(inputs.environment),
                max_output_bytes=inputs.max_output_bytes,
                cancellation=context.cancellation,
            )
        )
        return output_type(**result)
    except ScriptExecutionError as exc:
        message = f"Script exited with code {exc.exit_code}"
        raise StepFailure(
            1,
            message,
            error_result=_script_error_result(
                message=message,
                code=ErrorCode.BUSINESS_RULE_FAILED.value,
                category=ErrorCategory.BUSINESS,
                retryable=False,
                return_code=exc.exit_code,
                stdout=exc.stdout,
                stderr=exc.stderr,
            ),
        ) from exc
    except ScriptTimeoutError as exc:
        message = "Script execution timed out"
        raise StepFailure(
            1,
            message,
            message,
            code=ErrorCode.TIMEOUT_EXCEEDED.value,
            category=ErrorCategory.TIMEOUT,
            retryable=True,
        ) from exc
    except ScriptCancelledError as exc:
        message = "Script execution was cancelled"
        raise StepFailure(
            1,
            message,
            message,
            code=ErrorCode.CANCELLED.value,
            category=ErrorCategory.CANCELLED,
            retryable=False,
        ) from exc
    finally:
        _EXECUTE_SEMAPHORE.release()


class PythonScriptStep(ActionStep[ScriptInput, PythonScriptOutput]):
    def run(self, inputs: ScriptInput, context: ExecutionContext) -> PythonScriptOutput:
        return _run_script("python", inputs, context, PythonScriptOutput)


class BashScriptStep(ActionStep[ScriptInput, BashScriptOutput]):
    def run(self, inputs: ScriptInput, context: ExecutionContext) -> BashScriptOutput:
        return _run_script("bash", inputs, context, BashScriptOutput)


__all__ = [
    "BashScriptOutput",
    "BashScriptStep",
    "PythonScriptOutput",
    "PythonScriptStep",
    "ScriptInput",
    "ScriptOutput",
]
