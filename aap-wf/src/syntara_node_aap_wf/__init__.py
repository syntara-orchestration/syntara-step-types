"""AAP Workflow step: launches and observes an AAP workflow job template from a container."""

from __future__ import annotations

import threading

from syntara_aap_common import resolve_secret_extra_vars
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

_ERROR_CODES = {
    FailureCode.INVALID_INPUT: ErrorCode.INVALID_INPUT,
    FailureCode.AUTHENTICATION_FAILED: ErrorCode.AUTHENTICATION_FAILED,
    FailureCode.AUTHORIZATION_FAILED: ErrorCode.AUTHORIZATION_FAILED,
    FailureCode.NOT_FOUND: ErrorCode.NOT_FOUND,
    FailureCode.REMOTE_REJECTED: ErrorCode.BUSINESS_RULE_FAILED,
    FailureCode.UPSTREAM_TRANSIENT: ErrorCode.DEPENDENCY_FAILED,
    FailureCode.TIMEOUT: ErrorCode.TIMEOUT_EXCEEDED,
    FailureCode.OUTCOME_UNKNOWN: ErrorCode.UNKNOWN,
    FailureCode.POLICY_DENIED: ErrorCode.POLICY_DENIED,
    FailureCode.CANCELLED: ErrorCode.CANCELLED,
}

_ERROR_CATEGORIES = {
    FailureCode.INVALID_INPUT: ErrorCategory.VALIDATION,
    FailureCode.AUTHENTICATION_FAILED: ErrorCategory.AUTHENTICATION,
    FailureCode.AUTHORIZATION_FAILED: ErrorCategory.AUTHORIZATION,
    FailureCode.NOT_FOUND: ErrorCategory.DEPENDENCY,
    FailureCode.REMOTE_REJECTED: ErrorCategory.BUSINESS,
    FailureCode.UPSTREAM_TRANSIENT: ErrorCategory.DEPENDENCY,
    FailureCode.TIMEOUT: ErrorCategory.TIMEOUT,
    FailureCode.OUTCOME_UNKNOWN: ErrorCategory.UNKNOWN,
    FailureCode.POLICY_DENIED: ErrorCategory.POLICY,
    FailureCode.CANCELLED: ErrorCategory.CANCELLED,
}


def _to_step_failure(exc: ContainerInvocationError) -> StepFailure:
    """Map a ContainerInvocationError onto the SDK StepFailure surface."""
    error_code = _ERROR_CODES.get(exc.code, ErrorCode.INTERNAL_ERROR)
    category = _ERROR_CATEGORIES.get(exc.code, ErrorCategory.INTERNAL)
    return StepFailure(
        1,
        exc.safe_message,
        exc.safe_message,
        code=error_code.value,
        category=category,
        retryable=exc.retryable,
    )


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
                secret_extra_vars = resolve_secret_extra_vars(
                    inputs.extra_var_credentials,
                    context.runtime_context,
                    context.credential,
                )
                return execute_aap_wf(
                    inputs,
                    connection,
                    context.cancellation,
                    partial_result_reporter=lambda data: context.report_partial_result(
                        data, is_last=True
                    ),
                    secret_extra_vars=secret_extra_vars,
                )
            except ContainerInvocationError as exc:
                raise _to_step_failure(exc) from exc
        finally:
            _EXECUTE_SEMAPHORE.release()
