"""AAP job template step: launch and monitor a Controller job."""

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

from ._models import AAPJobTemplateInput, AAPJobTemplateOutput
from .executor import (
    AAPAuthenticationError,
    AAPAuthorizationError,
    AAPCancelledError,
    AAPExecutionError,
    AAPOutcomeUnknownError,
    AAPPolicyError,
    AAPTimeoutError,
    execute_aap_job_template,
)

_AAP_CREDENTIAL_ID = "syntara.aap.auth"
# Keep Execute RPC capacity available for Health and Cancel control calls.
_EXECUTE_SEMAPHORE = threading.Semaphore(8)


class AAPJobTemplateStep(ActionStep[AAPJobTemplateInput, AAPJobTemplateOutput]):
    """Launch an AAP job template and wait for its terminal result."""

    def run(self, inputs: AAPJobTemplateInput, context: ExecutionContext) -> AAPJobTemplateOutput:
        if not _EXECUTE_SEMAPHORE.acquire(blocking=False):
            raise StepFailure(
                1,
                "Server busy: too many concurrent AAP executions",
                "Server busy: too many concurrent AAP executions",
                code=ErrorCode.DEPENDENCY_FAILED.value,
                category=ErrorCategory.DEPENDENCY,
                retryable=True,
            )
        try:
            try:
                if context.cancelled:
                    raise AAPCancelledError("AAP job execution was cancelled before starting.")
                try:
                    credential_value = context.credential(_AAP_CREDENTIAL_ID).read()
                except CredentialAccessError as exc:
                    raise ContainerInvocationError(
                        FailureCode.POLICY_DENIED,
                        "The configured AAP credential is unavailable.",
                        retryable=False,
                        outcome="not_started",
                    ) from exc
                if not isinstance(credential_value, dict):
                    raise AAPPolicyError("The configured AAP credential is invalid.")
                secret_extra_vars = resolve_secret_extra_vars(
                    inputs.extra_var_credentials,
                    context.runtime_context,
                    context.credential,
                )
                return execute_aap_job_template(
                    inputs,
                    context.runtime_context,
                    credential_value,
                    context.cancellation,
                    partial_result_reporter=lambda data: context.report_partial_result(
                        data, is_last=True
                    ),
                    secret_extra_vars=secret_extra_vars,
                )
            except ContainerInvocationError:
                raise
            except AAPExecutionError as exc:
                if isinstance(exc, AAPCancelledError):
                    code, category, retryable = (
                        ErrorCode.CANCELLED,
                        ErrorCategory.CANCELLED,
                        False,
                    )
                elif isinstance(exc, AAPTimeoutError):
                    code, category, retryable = (
                        ErrorCode.TIMEOUT_EXCEEDED,
                        ErrorCategory.TIMEOUT,
                        False,
                    )
                elif isinstance(exc, AAPPolicyError):
                    code, category, retryable = (
                        ErrorCode.POLICY_DENIED,
                        ErrorCategory.POLICY,
                        False,
                    )
                elif isinstance(exc, AAPAuthenticationError):
                    code, category, retryable = (
                        ErrorCode.AUTHENTICATION_FAILED,
                        ErrorCategory.AUTHENTICATION,
                        False,
                    )
                elif isinstance(exc, AAPAuthorizationError):
                    code, category, retryable = (
                        ErrorCode.AUTHORIZATION_FAILED,
                        ErrorCategory.AUTHORIZATION,
                        False,
                    )
                elif isinstance(exc, AAPOutcomeUnknownError):
                    code, category, retryable = (
                        ErrorCode.UNKNOWN,
                        ErrorCategory.UNKNOWN,
                        False,
                    )
                elif exc.retryable:
                    code, category, retryable = (
                        ErrorCode.DEPENDENCY_FAILED,
                        ErrorCategory.DEPENDENCY,
                        True,
                    )
                else:
                    code, category, retryable = (
                        ErrorCode.BUSINESS_RULE_FAILED,
                        ErrorCategory.BUSINESS,
                        False,
                    )
                raise StepFailure(
                    1,
                    str(exc),
                    str(exc),
                    code=code.value,
                    category=category,
                    retryable=retryable,
                ) from exc
        finally:
            _EXECUTE_SEMAPHORE.release()


__all__ = ["AAPJobTemplateInput", "AAPJobTemplateOutput", "AAPJobTemplateStep"]
