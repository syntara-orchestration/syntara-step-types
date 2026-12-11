"""HTTP request step: makes an outbound HTTP call from a container."""

from __future__ import annotations

import base64
import threading
from urllib.parse import urlsplit

from syntara_plugin.runtime import (
    ActionStep,
    ContainerInvocationError,
    CredentialAccessError,
    ErrorCategory,
    ExecutionContext,
    FailureCode,
    StepFailure,
)

from ._models import HttpInput, HttpMethod, HttpOutput
from .executor import execute_http_request

__all__ = [
    "HttpInput",
    "HttpMethod",
    "HttpOutput",
    "HttpRequestStep",
]

# Hard admission limit: reserve 2 out of 10 gRPC threads for Cancel and Health RPCs.
# Without this, 10 simultaneous Execute calls starve all control-plane operations.
_EXECUTE_SEMAPHORE = threading.Semaphore(8)

_ERROR_CATEGORIES = {
    FailureCode.REMOTE_REJECTED: ErrorCategory.BUSINESS,
    FailureCode.UPSTREAM_TRANSIENT: ErrorCategory.DEPENDENCY,
    FailureCode.TIMEOUT: ErrorCategory.TIMEOUT,
    FailureCode.POLICY_DENIED: ErrorCategory.POLICY,
    FailureCode.CANCELLED: ErrorCategory.CANCELLED,
}
_ERROR_CODES = {
    FailureCode.REMOTE_REJECTED: "BUSINESS_RULE_FAILED",
    FailureCode.UPSTREAM_TRANSIENT: "DEPENDENCY_FAILED",
    FailureCode.TIMEOUT: "TIMEOUT_EXCEEDED",
    FailureCode.POLICY_DENIED: "POLICY_DENIED",
    FailureCode.CANCELLED: "CANCELLED",
}
_HTTP_ENDPOINT_CONTEXT_KEY = "httpEndpoint"
_HTTP_ALLOWED_HOSTS_CONTEXT_KEY = "workflowHttpRequestAllowedHosts"
_HTTP_BEARER_RECIPE = "syntara.http.bearer"
_HTTP_CREDENTIAL_RECIPE = "syntara.http.credential"


def _credential_destination_matches(url: str, endpoint: object) -> bool:
    """Require credentialed requests to target the selected HTTPS integration origin."""
    if not isinstance(endpoint, str):
        return False
    try:
        target = urlsplit(url)
        configured = urlsplit(endpoint)
        target_host = target.hostname
        configured_host = configured.hostname
        if (
            target.scheme.lower() != "https"
            or configured.scheme.lower() != "https"
            or target_host is None
            or configured_host is None
            or target.port == 0
            or configured.port == 0
            or target.username is not None
            or target.password is not None
            or configured.username is not None
            or configured.password is not None
            or configured.path not in {"", "/"}
            or configured.query
            or configured.fragment
        ):
            return False
        return (target_host.casefold(), target.port if target.port is not None else 443) == (
            configured_host.casefold(),
            configured.port if configured.port is not None else 443,
        )
    except ValueError:
        return False


def _replace_header(headers: dict[str, str], name: str, value: str) -> None:
    """Replace a header case-insensitively to avoid duplicate auth values."""
    for existing in tuple(headers):
        if existing.casefold() == name.casefold():
            del headers[existing]
    headers[name] = value


def _credential_failure(message: str) -> ContainerInvocationError:
    """Return a safe, terminal credential validation error."""
    return ContainerInvocationError(
        FailureCode.POLICY_DENIED,
        message,
        retryable=False,
        outcome="not_started",
    )


def _allowed_http_hosts(context: ExecutionContext) -> frozenset[str]:
    """Read the trusted AO host policy from runtime context, never action inputs."""
    configured = context.runtime_context.get(_HTTP_ALLOWED_HOSTS_CONTEXT_KEY, [])
    if not isinstance(configured, list) or any(
        not isinstance(host, str) or not host.strip() for host in configured
    ):
        raise ContainerInvocationError(
            FailureCode.POLICY_DENIED,
            "The trusted HTTP host policy is invalid.",
            retryable=False,
            outcome="not_started",
        )
    return frozenset(host.casefold().rstrip(".") for host in configured)


def _request_with_http_credential(inputs: HttpInput, context: ExecutionContext) -> HttpInput:
    """Resolve one bound HTTP credential into request headers or a secret URL."""
    credential_name = inputs.credential_name
    if credential_name is None:
        return inputs

    if credential_name == _HTTP_BEARER_RECIPE and not _credential_destination_matches(
        inputs.url or "", context.runtime_context.get(_HTTP_ENDPOINT_CONTEXT_KEY)
    ):
        raise _credential_failure(
            "Credentialed HTTP requests must use the configured HTTPS endpoint."
        )

    if credential_name not in {_HTTP_BEARER_RECIPE, _HTTP_CREDENTIAL_RECIPE}:
        raise _credential_failure("The configured HTTP credential type is unsupported.")

    try:
        credential = context.credential(credential_name).read()
    except CredentialAccessError as exc:
        raise _credential_failure("The configured HTTP credential is unavailable.") from exc
    auth_type: object
    bearer_token: object
    if credential_name == _HTTP_BEARER_RECIPE:
        auth_type = "bearer"
        bearer_token = credential.get("token")
    else:
        auth_type = credential.get("auth_type")
        bearer_token = credential.get("bearer_token")

    headers = dict(inputs.headers)
    request_url = inputs.url

    if auth_type == "bearer":
        if not isinstance(bearer_token, str) or not bearer_token:
            raise _credential_failure("The configured bearer credential is unavailable.")
        _replace_header(headers, "Authorization", f"Bearer {bearer_token}")
    elif auth_type == "basic":
        username = credential.get("basic_username") or credential.get("username")
        password = credential.get("basic_password")
        if password is None:
            password = credential.get("password", "")
        if not isinstance(username, str) or not username or not isinstance(password, str):
            raise _credential_failure(
                "The configured basic authentication credential is unavailable."
            )
        encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        _replace_header(headers, "Authorization", f"Basic {encoded}")
    elif auth_type == "api_key":
        api_key = credential.get("api_key") or credential.get("llm_api_key")
        if not isinstance(api_key, str) or not api_key:
            raise _credential_failure("The configured API key credential is unavailable.")
        _replace_header(headers, "X-API-Key", api_key)
    elif auth_type == "url":
        secret_url = credential.get("secret_url") or credential.get("url")
        if not isinstance(secret_url, str) or not secret_url:
            raise _credential_failure("The configured Secret URL credential is unavailable.")
        if request_url:
            raise _credential_failure(
                "A Secret URL credential cannot be combined with an explicit request URL."
            )
        request_url = secret_url
    else:
        raise _credential_failure(
            "The configured HTTP credential has an unsupported authentication type."
        )

    return inputs.model_copy(update={"url": request_url, "headers": headers})


class HttpRequestStep(ActionStep[HttpInput, HttpOutput]):
    """Make an outbound HTTP request and return the response as typed output."""

    def run(self, inputs: HttpInput, context: ExecutionContext) -> HttpOutput:
        if not _EXECUTE_SEMAPHORE.acquire(blocking=False):
            raise StepFailure(
                1,
                "Server busy: too many concurrent executions",
                "Server busy: too many concurrent executions",
                code="RESOURCE_EXHAUSTED",
                category=ErrorCategory.DEPENDENCY,
                retryable=True,
            )
        try:
            try:
                request_inputs = _request_with_http_credential(inputs, context)
                if not request_inputs.url:
                    raise _credential_failure("A request URL or Secret URL credential is required.")
                return execute_http_request(
                    request_inputs,
                    context.cancellation,
                    allowed_hosts=_allowed_http_hosts(context),
                )
            except ContainerInvocationError as exc:
                code = _ERROR_CODES.get(exc.code, "INTERNAL_ERROR")
                category = _ERROR_CATEGORIES.get(exc.code, ErrorCategory.INTERNAL)
                raise StepFailure(
                    1,
                    exc.safe_message,
                    exc.safe_message,
                    code=code,
                    category=category,
                    retryable=exc.retryable,
                ) from exc
        finally:
            _EXECUTE_SEMAPHORE.release()
