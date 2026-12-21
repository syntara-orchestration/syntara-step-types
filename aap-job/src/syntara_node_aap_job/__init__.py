"""AAP job template step: launch and monitor a Controller job."""

from __future__ import annotations

import threading
from collections.abc import Mapping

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
from syntara_aap_common import AAP_CREDENTIAL_NAME, to_step_failure

from ._models import AAPJobTemplateInput, AAPJobTemplateOutput
from ._auth import resolve_aap_connection, validate_aap_integration
from .executor import (
    AAPAuthenticationError,
    AAPAuthorizationError,
    AAPCancelledError,
    AAPExecutionError,
    AAPInputError,
    AAPNotFoundError,
    AAPOutcomeUnknownError,
    AAPPolicyError,
    AAPTimeoutError,
    execute_aap_job_template,
)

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
                integration = validate_aap_integration(context.runtime_context)
                try:
                    credential_value = context.credential(AAP_CREDENTIAL_NAME).read()
                except CredentialAccessError as exc:
                    raise ContainerInvocationError(
                        FailureCode.POLICY_DENIED,
                        "The configured AAP credential is unavailable.",
                        retryable=False,
                        outcome="not_started",
                    ) from exc
                if not isinstance(credential_value, Mapping):
                    raise ContainerInvocationError(
                        FailureCode.POLICY_DENIED,
                        "The configured AAP credential is invalid.",
                        retryable=False,
                        outcome="not_started",
                    )
                connection = resolve_aap_connection(integration, credential_value)
                return execute_aap_job_template(
                    inputs,
                    connection,
                    context.cancellation,
                    partial_result_reporter=lambda data: context.report_partial_result(
                        data, is_last=True
                    ),
                )
            except ContainerInvocationError as exc:
                raise to_step_failure(exc) from exc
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
                elif isinstance(exc, AAPNotFoundError):
                    code, category, retryable = (
                        ErrorCode.NOT_FOUND,
                        ErrorCategory.DEPENDENCY,
                        False,
                    )
                elif isinstance(exc, AAPInputError):
                    code, category, retryable = (
                        ErrorCode.INVALID_INPUT,
                        ErrorCategory.VALIDATION,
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
