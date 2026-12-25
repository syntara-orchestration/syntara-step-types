"""AAP Workflow step: launches and observes an AAP workflow job template from a container."""

from __future__ import annotations

import threading

from syntara_aap_common import to_step_failure
from syntara_plugin.runtime import (
    ActionStep,
    ContainerInvocationError,
    CredentialAccessError,
    ErrorCategory,
    ErrorCode,
    ExecutionContext,
    FailureCode,
    StepFailure,
)

from ._auth import AAP_CREDENTIAL_NAME, resolve_aap_connection, validate_aap_integration
from ._models import AapWfInput, AapWfOutput
from .executor import execute_aap_wf

__all__ = [
    "AapWfInput",
    "AapWfOutput",
    "AapWfStep",
]

# Hard admission limit: reserve 2 out of 10 gRPC threads for Cancel and Health RPCs.
_EXECUTE_SEMAPHORE = threading.Semaphore(8)


class AapWfStep(ActionStep[AapWfInput, AapWfOutput]):
    """Launch an AAP workflow job template and observe it to a terminal status.

    The integration endpoint, TLS material, and credential arrive through the
    SDK runtime (runtime_context + the declared ``syntara.aap.auth``),
    never as author input.
    """

    def run(self, inputs: AapWfInput, context: ExecutionContext) -> AapWfOutput:
        if not _EXECUTE_SEMAPHORE.acquire(blocking=False):
            raise StepFailure(
                1,
                "Server busy: too many concurrent executions",
                "Server busy: too many concurrent executions",
                code=ErrorCode.DEPENDENCY_FAILED.value,
                category=ErrorCategory.DEPENDENCY,
                retryable=True,
            )
        try:
            try:
                # Validate the integration destination before touching credentials,
                # mirroring the HTTP step's guard ordering.
                integration = validate_aap_integration(context.runtime_context)
                try:
                    credential_doc = context.credential(AAP_CREDENTIAL_NAME).read()
                except CredentialAccessError as exc:
                    raise ContainerInvocationError(
                        FailureCode.POLICY_DENIED,
                        "The configured AAP credential is unavailable.",
                        retryable=False,
                        outcome="not_started",
                    ) from exc
                connection = resolve_aap_connection(integration, credential_doc)
                return execute_aap_wf(
                    inputs,
                    connection,
                    context.cancellation,
                    partial_result_reporter=lambda data: context.report_partial_result(
                        data, is_last=True
                    ),
                )
            except ContainerInvocationError as exc:
                raise to_step_failure(exc) from exc
        finally:
            _EXECUTE_SEMAPHORE.release()
