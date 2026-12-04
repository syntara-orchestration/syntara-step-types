"""Async subprocess execution for the script step."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from syntara_plugin.contracts import CanonicalJsonError, canonical_json_bytes

logger = logging.getLogger(__name__)

SAFE_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LOGNAME",
        "PATH",
        "SHELL",
        "TEMP",
        "TERM",
        "TMP",
        "TMPDIR",
        "TZ",
        "USER",
    }
)

# Keep the established conservative default. Callers can request a larger
# per-stream capture; the complete serialized output is bounded separately.
DEFAULT_MAX_OUTPUT_BYTES = 276_480  # 270 KB per stream
# Two streams x eight admitted invocations retain at most 32 MiB of raw output.
# Decoding and JSON serialization require additional bounded working memory.
MAX_CAPTURE_BYTES = 2_097_152  # 2048 KiB per stream
MAX_SERIALIZED_RESULT_BYTES = 2_000_000
_AGGREGATE_OUTPUT_TRUNCATION_NOTICE = (
    "\n[Output truncated: combined serialized result exceeded "
    f"{MAX_SERIALIZED_RESULT_BYTES} byte limit]"
)
MAX_ENV_VAR_LENGTH = 32768
SCRIPT_CLEANUP_TERMINATE_TIMEOUT = 1.0
SCRIPT_CLEANUP_KILL_TIMEOUT = 0.5


class ScriptExecutionError(Exception):
    """Raised when the script subprocess exits with a non-zero code."""

    def __init__(self, message: str, exit_code: int, stdout: str, stderr: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class ScriptTimeoutError(Exception):
    """Raised when script execution exceeds the allowed timeout."""


class ScriptCancelledError(Exception):
    """Raised when script execution is cancelled."""


async def _cleanup_process(process: asyncio.subprocess.Process, process_group_id: int) -> None:
    """Clean up process and all descendants in its process group."""
    # First, try to terminate the direct process if still running
    if process.returncode is None:
        try:
            os.killpg(process_group_id, signal.SIGTERM)
            await asyncio.wait_for(process.wait(), timeout=SCRIPT_CLEANUP_TERMINATE_TIMEOUT)
        except TimeoutError:
            try:
                os.killpg(process_group_id, signal.SIGKILL)
                await asyncio.wait_for(process.wait(), timeout=SCRIPT_CLEANUP_KILL_TIMEOUT)
            except (TimeoutError, ProcessLookupError):
                pass
        except ProcessLookupError:
            pass

    # Clean up any surviving process group members (background descendants).
    # SIGTERM is best-effort; SIGKILL follows immediately because we have no
    # asyncio handle to any background descendant — there is nothing to await.
    try:
        os.killpg(process_group_id, signal.SIGTERM)
    except ProcessLookupError:
        pass  # Process group already gone

    try:
        os.killpg(process_group_id, signal.SIGKILL)
    except ProcessLookupError:
        pass  # Process group already gone

    if process.stdin and not process.stdin.is_closing():
        process.stdin.close()
        with contextlib.suppress(Exception):
            await process.stdin.wait_closed()

    if hasattr(process, "_transport") and process._transport is not None:  # noqa: SLF001
        with contextlib.suppress(Exception):
            process._transport.close()  # noqa: SLF001


async def _read_stream_limited(
    stream: asyncio.StreamReader,
    max_bytes: int,
) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total_buffered = 0
    truncated = False

    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if not truncated:
            remaining = max_bytes - total_buffered
            if len(chunk) <= remaining:
                chunks.append(chunk)
                total_buffered += len(chunk)
            else:
                chunks.append(chunk[:remaining])
                total_buffered += remaining
                truncated = True

    return b"".join(chunks), truncated


async def _communicate_limited(
    process: asyncio.subprocess.Process,
    max_output_bytes: int,
) -> tuple[bytes, bytes, bool, bool]:
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("subprocess created without PIPE for stdout/stderr")
    (stdout_bytes, stdout_truncated), (stderr_bytes, stderr_truncated) = await asyncio.gather(
        _read_stream_limited(process.stdout, max_output_bytes),
        _read_stream_limited(process.stderr, max_output_bytes),
    )
    await process.wait()
    return stdout_bytes, stderr_bytes, stdout_truncated, stderr_truncated


def _get_cgroup_memory_limit() -> int | None:
    for cgroup_path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            value = Path(cgroup_path).read_text().strip()
            if value == "max":
                return None
            return int(value)
        except (ValueError, OSError):
            continue
    return None


def _create_python_launcher_with_limit(user_code: str, max_bytes: int) -> str:
    """Create a Python launcher that applies resource limits before executing user code.

    This preserves the user code's module semantics (e.g., __future__ imports).
    """
    return f"""import resource
import sys

# Apply memory limit
resource.setrlimit(resource.RLIMIT_AS, ({max_bytes}, {max_bytes}))

# Execute user code
exec(compile({user_code!r}, '<script>', 'exec'))
"""


def _sanitize_env_value(value: object) -> str:
    str_value = json.dumps(value) if isinstance(value, dict | list) else str(value)
    if "\0" in str_value:
        raise ValueError("Environment variable values cannot contain null bytes")
    if len(str_value) > MAX_ENV_VAR_LENGTH:
        raise ValueError(
            f"Environment variable value exceeds maximum length ({MAX_ENV_VAR_LENGTH} bytes)"
        )
    return str_value


def _prepare_script_env(environment: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in SAFE_ENV_ALLOWLIST}
    if environment:
        for key, value in environment.items():
            env[key] = _sanitize_env_value(value)
    return env


async def _monitor_cancellation(cancellation: Any) -> None:
    """Monitor cancellation event and raise when set (PR #8 review fix: wire cancellation)."""
    if cancellation is None:
        # No cancellation support - wait forever
        await asyncio.Event().wait()
        return

    # Poll cancellation event periodically
    while True:
        if hasattr(cancellation, "is_set") and cancellation.is_set():
            raise asyncio.CancelledError("Script execution cancelled")
        await asyncio.sleep(0.1)  # Check every 100ms


async def _execute_script_common(
    command: list[str],
    environment: dict[str, str] | None = None,
    timeout_seconds: float | None = None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    cancellation: Any = None,
) -> dict[str, Any]:
    if not 0 < max_output_bytes <= MAX_CAPTURE_BYTES:
        raise ValueError(f"max_output_bytes must be between 1 and {MAX_CAPTURE_BYTES}")
    env = _prepare_script_env(environment)
    process = None
    process_group_id = None

    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        process_group_id = process.pid

        # Create tasks for script execution and cancellation monitoring
        execute_task = asyncio.create_task(_communicate_limited(process, max_output_bytes))
        cancel_task = asyncio.create_task(_monitor_cancellation(cancellation))

        # Race between execution, timeout, and cancellation
        try:
            done, pending = await asyncio.wait(
                [execute_task, cancel_task],
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )

            # Cancel any still-running tasks
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

            # Check what completed (PR #8 review fix: distinguish timeout from cancellation)
            if execute_task in done:
                # Script completed normally
                stdout_bytes, stderr_bytes, stdout_truncated, stderr_truncated = await execute_task
            elif cancel_task in done:
                # Cancellation occurred
                raise ScriptCancelledError("Script execution was cancelled")
            else:
                # Timeout occurred (no tasks completed)
                raise ScriptTimeoutError("Script execution timed out")

        except TimeoutError as exc:
            # Explicit timeout from asyncio.wait timeout parameter
            raise ScriptTimeoutError("Script execution timed out") from exc
        except asyncio.CancelledError as exc:
            # Cancellation during task execution
            raise ScriptCancelledError("Script execution was cancelled") from exc
        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")

        if stdout_truncated or stderr_truncated:
            notice = (
                f"\n[Output truncated: exceeded {max_output_bytes} byte limit"
                f" (stdout: {'truncated' if stdout_truncated else 'complete'}"
                f", stderr: {'truncated' if stderr_truncated else 'complete'})]"
            )
            stderr = stderr + notice

        returncode = process.returncode
        if returncode is None:
            raise RuntimeError("Process returncode is None after communicate()")

        if returncode != 0:
            error_msg = f"Script failed with exit code {returncode}"
            if stderr:
                error_msg += f": {stderr.strip()}"
            raise ScriptExecutionError(
                message=error_msg, exit_code=returncode, stdout=stdout, stderr=stderr
            )

        return {"stdout": stdout, "stderr": stderr, "return_code": returncode}

    except (
        ScriptExecutionError,
        ScriptTimeoutError,
        ScriptCancelledError,
        RuntimeError,
        ValueError,
    ):
        raise
    except TimeoutError as exc:
        raise ScriptTimeoutError("Script execution timed out") from exc
    except subprocess.SubprocessError as exc:
        raise ScriptExecutionError(
            message=f"Subprocess error: {exc}", exit_code=-1, stdout="", stderr=str(exc)
        ) from exc
    except Exception as exc:
        raise ScriptExecutionError(
            message=f"Unexpected error executing script: {exc}",
            exit_code=-1,
            stdout="",
            stderr=str(exc),
        ) from exc
    finally:
        if process and process_group_id:
            await _cleanup_process(process, process_group_id)


def _utf8_prefix(value: str, byte_limit: int) -> str:
    """Return the longest valid UTF-8 prefix that fits the byte limit."""
    return value.encode("utf-8")[:byte_limit].decode("utf-8", errors="ignore")


def _fit_serialized_result(
    result: dict[str, Any],
    *,
    byte_limit: int = MAX_SERIALIZED_RESULT_BYTES,
    notice: str = _AGGREGATE_OUTPUT_TRUNCATION_NOTICE,
) -> dict[str, Any]:
    """Trim combined stdout/stderr to the inline result budget when necessary."""
    if len(canonical_json_bytes(result)) <= byte_limit:
        return result

    result = dict(result)
    if "stdout_json" in result:
        result["stdout_json"] = None
        if len(canonical_json_bytes(result)) <= byte_limit:
            return result

    stdout = result["stdout"]
    stderr = result["stderr"]
    stdout_size = len(stdout.encode("utf-8"))
    stderr_size = len(stderr.encode("utf-8"))
    total_size = stdout_size + stderr_size

    def candidate_for(retained_bytes: int) -> dict[str, Any]:
        if total_size:
            stdout_bytes = retained_bytes * stdout_size // total_size
            stderr_bytes = retained_bytes - stdout_bytes
        else:
            stdout_bytes = 0
            stderr_bytes = 0
        candidate = dict(result)
        candidate["stdout"] = _utf8_prefix(stdout, stdout_bytes)
        candidate["stderr"] = _utf8_prefix(stderr, stderr_bytes) + notice
        return candidate

    low = 0
    high = total_size
    best = candidate_for(0)
    while low <= high:
        retained_bytes = (low + high) // 2
        candidate = candidate_for(retained_bytes)
        if len(canonical_json_bytes(candidate)) <= byte_limit:
            best = candidate
            low = retained_bytes + 1
        else:
            high = retained_bytes - 1
    return best


async def run_script_async(
    language: str,
    code: str,
    environment: dict[str, str],
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    cancellation: Any = None,
) -> dict[str, Any]:
    """Execute a script and return a raw result dict.

    Returns return_code, stdout, and stderr, with stdout_json for Python scripts.
    Raises ScriptExecutionError or ScriptTimeoutError on failure.

    Args:
        language: Script language (python or bash)
        code: Script source code
        environment: Environment variables
        max_output_bytes: Per-stream capture limit in bytes (stdout and stderr each).
            Defaults to DEFAULT_MAX_OUTPUT_BYTES (~270 KB). Output beyond this is
            truncated with a notice appended to stderr.
        cancellation: Cancellation event from ExecutionContext (checked periodically)

    Note:
        The SDK sets the cancellation event when the gRPC deadline expires or the
        caller cancels. This step monitors that event via _monitor_cancellation and
        terminates the subprocess process group when it fires. The 600 s timeout
        passed to _execute_script_common is a hard fallback only — it does not
        replace the SDK-level cancellation signal.
    """
    command = _build_script_command(language, code, _get_cgroup_memory_limit())

    # Use cancellation event from SDK for timeout, with 10min fallback
    result = await _execute_script_common(
        command,
        environment,
        timeout_seconds=600.0,
        max_output_bytes=max_output_bytes,
        cancellation=cancellation,
    )

    final_result = result
    if language == "python":
        final_result = {**result, "stdout_json": _parse_python_stdout_json(result["stdout"])}

    # Bound the complete result so it fits the SDK inline-result limit.
    # Use actual serialization instead of estimation to:
    # - Handle falsy JSON values correctly (0, False, [], "" are not counted as 0 bytes)
    # - Account for exact escaping overhead (control chars = 100%, not 20%)
    # - Handle all JSON types (int, bool, None, list, dict, str)
    return _fit_serialized_result(final_result)


def _build_script_command(language: str, code: str, cgroup_limit: int | None) -> list[str]:
    if language == "bash":
        if cgroup_limit:
            ulimit_kb = int(cgroup_limit * 0.75 / 1024)
            code = f"ulimit -v {ulimit_kb}\n{code}"
        return ["bash", "-c", code]

    if cgroup_limit:
        code = _create_python_launcher_with_limit(code, int(cgroup_limit * 0.75))
    return [sys.executable, "-c", code]


def _parse_python_stdout_json(stdout: str) -> Any | None:
    if not stdout.strip():
        return None

    parsed = _parse_canonical_json(stdout)
    if parsed is not _UNSUPPORTED_JSON and parsed is not None:
        return parsed

    lines = [line for line in stdout.strip().split("\n") if line.strip()]
    if lines:
        parsed = _parse_canonical_json(lines[-1])
        if parsed is not _UNSUPPORTED_JSON and parsed is not None:
            return parsed
    return None


_UNSUPPORTED_JSON = object()


def _parse_canonical_json(value: str) -> Any:
    """Parse JSON only when its value has a supported canonical representation."""
    try:
        parsed = json.loads(value)
        canonical_json_bytes(parsed)
    except (CanonicalJsonError, ValueError, RecursionError):
        return _UNSUPPORTED_JSON
    return parsed
