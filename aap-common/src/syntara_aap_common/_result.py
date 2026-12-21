"""Shared serialized result-size policy for AAP actions."""

from __future__ import annotations

import json
from typing import Any, Literal, Protocol

from syntara_plugin.runtime import ContainerInvocationError, FailureCode

from .constants import MAX_RESULT_BYTES


class _ModelDump(Protocol):
    def model_dump(self, *, mode: Literal["json"]) -> dict[str, Any]: ...


def ensure_result_size[T: _ModelDump](output: T, result_name: str) -> T:
    """Reject an oversized serialized result without removing any fields."""
    model_dump = output.model_dump
    serialized = json.dumps(model_dump(mode="json"), separators=(",", ":"))
    serialized_size = len(serialized.encode("utf-8"))
    if serialized_size > MAX_RESULT_BYTES:
        raise ContainerInvocationError(
            FailureCode.POLICY_DENIED,
            f"{result_name} is {serialized_size} bytes, exceeding the "
            f"{MAX_RESULT_BYTES} byte limit.",
            retryable=False,
            outcome="not_completed",
        )
    return output
