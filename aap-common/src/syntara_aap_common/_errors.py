"""Map common AAP runtime failures onto the SDK's StepFailure surface."""

from syntara_plugin.runtime import (
    ContainerInvocationError,
    ErrorCategory,
    ErrorCode,
    FailureCode,
    StepFailure,
)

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


def to_step_failure(exc: ContainerInvocationError) -> StepFailure:
    code = _ERROR_CODES.get(exc.code, ErrorCode.INTERNAL_ERROR)
    category = _ERROR_CATEGORIES.get(exc.code, ErrorCategory.INTERNAL)
    return StepFailure(
        1,
        exc.safe_message,
        exc.safe_message,
        code=code.value,
        category=category,
        retryable=exc.retryable,
    )
