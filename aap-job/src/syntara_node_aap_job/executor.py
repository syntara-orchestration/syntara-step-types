"""AAP Controller API operations for the job template step."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from threading import Event
from typing import Any

import httpx
from syntara_aap_common import (
    LAUNCH_TOKEN_EXTRA_VAR,
    LABEL_NAME_PATTERN,
    MAX_LABELS,
    MAX_LABEL_LENGTH,
    MAX_CONSECUTIVE_POLL_ERRORS,
    MAX_RESOLUTION_ATTEMPTS,
    POLL_INTERVAL_SECONDS,
    RESOLUTION_BACKOFF_SECONDS,
    build_http_verify,
    ensure_result_size,
)
from ._auth import AapResolvedAuth
from ._models import AAPJobTemplateInput, AAPJobTemplateOutput

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_RETRYABLE_LAUNCH_STATUS = frozenset({429})
_AMBIGUOUS_LAUNCH_STATUS = frozenset({500, 502, 503, 504})
_TERMINAL_STATUSES = frozenset({"successful", "failed", "error", "canceled"})
_RESOURCE_LABELS = {
    "job_templates": "job template",
    "inventories": "inventory",
    "instance_groups": "instance group",
    "organizations": "organization",
}
logger = logging.getLogger(__name__)
_EXECUTION_DEADLINE: ContextVar[float | None] = ContextVar(
    "aap_job_execution_deadline", default=None
)


class AAPExecutionError(Exception):
    """Safe-to-report AAP error with retry classification."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class AAPCancelledError(AAPExecutionError):
    """Raised after a running Controller job is asked to cancel."""


class AAPTimeoutError(AAPExecutionError):
    """Raised when the configured job timeout expires."""


class AAPPolicyError(AAPExecutionError):
    """Raised when trusted connection or credential metadata is invalid."""


class AAPAuthenticationError(AAPExecutionError):
    """Raised when AAP rejects the configured authentication credentials."""


class AAPAuthorizationError(AAPExecutionError):
    """Raised when the authenticated AAP user lacks permission for an operation."""


class AAPNotFoundError(AAPExecutionError):
    """Raised when a requested AAP resource does not exist."""


class AAPInputError(AAPExecutionError):
    """Raised when an author-supplied value is invalid for AAP."""


class AAPOutcomeUnknownError(AAPExecutionError):
    """Raised when AAP may have accepted a launch but its outcome is ambiguous."""


def _http_verify(connection: AapResolvedAuth) -> bool | ssl.SSLContext:
    return build_http_verify(connection)


def _status_error(
    response: httpx.Response,
    operation: str,
    retryable_status_codes: frozenset[int] = _RETRYABLE_STATUS,
) -> AAPExecutionError:
    code = response.status_code
    message = f"AAP {operation} failed with HTTP {code}."
    if code == 401:
        return AAPAuthenticationError(message)
    if code == 403:
        return AAPAuthorizationError(message)
    if code == 404:
        return AAPNotFoundError(message)
    if operation == "job template launch" and code in _AMBIGUOUS_LAUNCH_STATUS:
        return AAPOutcomeUnknownError(
            "AAP returned an ambiguous response to the job launch; the job may have been created."
        )
    return AAPExecutionError(
        message,
        retryable=code in retryable_status_codes,
    )


def _request_timeout(
    client: httpx.AsyncClient, requested: float | httpx.Timeout | None = None
) -> float | httpx.Timeout:
    """Limit requests to the remaining execution budget when one is active."""
    deadline = _EXECUTION_DEADLINE.get()
    if deadline is None:
        return requested if requested is not None else client.timeout

    client_timeout = client.timeout
    if isinstance(requested, httpx.Timeout):
        read_timeout = requested.read or client_timeout.read or 30.0
        connect_timeout = requested.connect or client_timeout.connect or 10.0
    elif isinstance(requested, (float, int)):
        read_timeout = float(requested)
        connect_timeout = float(requested)
    else:
        read_timeout = client_timeout.read or 30.0
        connect_timeout = client_timeout.connect or 10.0
    remaining = max(deadline - time.monotonic(), 0.001)
    return httpx.Timeout(
        min(read_timeout, remaining), connect=min(connect_timeout, remaining)
    )


async def _await_with_execution_deadline[T](operation: Awaitable[T]) -> T:
    deadline = _EXECUTION_DEADLINE.get()
    if deadline is None:
        return await operation
    async with asyncio.timeout(max(deadline - time.monotonic(), 0.001)):
        return await operation


async def _request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
    operation: str,
    retryable_network_error: bool = False,
    retryable_status_codes: frozenset[int] = _RETRYABLE_STATUS,
    **kwargs: Any,
) -> httpx.Response:
    retryable_network_error = retryable_network_error or method.upper() == "GET"
    kwargs["timeout"] = _request_timeout(client, kwargs.get("timeout"))
    try:
        response = await _await_with_execution_deadline(
            client.request(method, url, headers=headers, auth=basic_auth, **kwargs)
        )
    except httpx.ConnectError as exc:
        if operation == "job template launch":
            raise AAPExecutionError(
                "Failed to connect to AAP for the job launch.", retryable=True
            ) from exc
        raise AAPExecutionError(
            f"AAP {operation} could not connect ({type(exc).__name__}).",
            retryable=retryable_network_error,
        ) from exc
    except (httpx.TimeoutException, TimeoutError) as exc:
        if operation == "job template launch":
            raise AAPOutcomeUnknownError(
                "AAP job launch timed out; the job may have been created."
            ) from exc
        raise AAPExecutionError(
            f"AAP {operation} timed out.",
            retryable=retryable_network_error,
        ) from exc
    except httpx.HTTPError as exc:
        if operation == "job template launch":
            raise AAPOutcomeUnknownError(
                "AAP job launch could not be confirmed; the job may have been created."
            ) from exc
        raise AAPExecutionError(
            f"AAP {operation} could not connect ({type(exc).__name__}).",
            retryable=retryable_network_error,
        ) from exc
    if response.is_error:
        raise _status_error(response, operation, retryable_status_codes)
    return response


def _response_results(response: httpx.Response, resource: str) -> list[Mapping[str, Any]]:
    """Return a validated Controller results array without leaking its payload."""
    label = _RESOURCE_LABELS.get(resource, resource.replace("_", " "))
    try:
        payload = response.json()
        if not isinstance(payload, Mapping):
            raise TypeError
        results = payload.get("results", [])
        if not isinstance(results, list) or any(not isinstance(item, Mapping) for item in results):
            raise TypeError
        return results
    except (ValueError, TypeError, AttributeError) as exc:
        raise AAPExecutionError(f"AAP returned an invalid {label} lookup response.") from exc


async def _with_resolution_retries[T](
    operation: Callable[[], Awaitable[T]], what: str
) -> T:
    """Retry transient reads before the non-idempotent launch request."""
    last_error: AAPExecutionError | None = None
    for attempt in range(MAX_RESOLUTION_ATTEMPTS):
        deadline = _EXECUTION_DEADLINE.get()
        if deadline is not None and time.monotonic() >= deadline:
            raise AAPTimeoutError(
                "AAP job execution timed out during pre-launch resolution; the job was not launched."
            ) from last_error
        try:
            return await operation()
        except AAPExecutionError as exc:
            if not exc.retryable:
                raise
            last_error = exc
        except httpx.HTTPError as exc:
            last_error = AAPExecutionError(
                f"AAP {what} could not connect ({type(exc).__name__}).", retryable=True
            )
        if attempt + 1 < MAX_RESOLUTION_ATTEMPTS:
            delay = RESOLUTION_BACKOFF_SECONDS
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AAPTimeoutError(
                        "AAP job execution timed out during pre-launch resolution; the job was not launched."
                    ) from last_error
                delay = min(delay, remaining)
            await asyncio.sleep(delay)
    deadline = _EXECUTION_DEADLINE.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise AAPTimeoutError(
            "AAP job execution timed out during pre-launch resolution; the job was not launched."
        ) from last_error
    raise AAPExecutionError(
        f"AAP {what} failed after {MAX_RESOLUTION_ATTEMPTS} attempts.", retryable=True
    ) from last_error


async def _template_details(
    client: httpx.AsyncClient,
    template_id: int,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> Mapping[str, Any]:
    response = await _request(
        client,
        "GET",
        f"{base_url}/api/controller/v2/job_templates/{template_id}/",
        headers=headers,
        basic_auth=basic_auth,
        operation="job template detail lookup",
    )
    try:
        details = response.json()
    except ValueError as exc:
        raise AAPExecutionError("AAP returned invalid job template detail data.", retryable=True) from exc
    if not isinstance(details, Mapping):
        raise AAPExecutionError("AAP returned invalid job template detail data.", retryable=True)
    return details


async def _lookup_by_name(
    client: httpx.AsyncClient,
    name: str,
    organization: str | int,
    resource: str,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> int:
    response = await _request(
        client,
        "GET",
        f"{base_url}/api/controller/v2/{resource}/",
        headers=headers,
        basic_auth=basic_auth,
        operation=f"{resource.replace('_', ' ')} lookup",
        params={
            "name": name,
            **(
                {"organization": organization}
                if isinstance(organization, int)
                else {"organization__name": organization}
            ),
        },
    )
    results = _response_results(response, resource)
    label = _RESOURCE_LABELS.get(resource, resource.replace("_", " "))
    if len(results) != 1:
        if not results:
            raise AAPNotFoundError(
                f"{label.capitalize()} '{name}' was not found in organization "
                f"'{organization}'."
            )
        raise AAPExecutionError(
            f"Multiple {resource.replace('_', ' ')} named '{name}' were found in that organization."
        )
    try:
        return int(results[0]["id"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise AAPExecutionError(
            f"AAP returned an invalid ID for {resource.replace('_', ' ')} '{name}'."
        ) from exc


async def _organization_id(
    client: httpx.AsyncClient,
    name: str,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> int:
    response = await _request(
        client,
        "GET",
        f"{base_url}/api/controller/v2/organizations/",
        headers=headers,
        basic_auth=basic_auth,
        operation="organization lookup",
        params={"name": name},
    )
    results = _response_results(response, "organizations")
    if not results:
        raise AAPNotFoundError(f"Organization '{name}' was not found.")
    if len(results) != 1:
        raise AAPExecutionError(f"Multiple organizations named '{name}' were found.")
    try:
        return int(results[0]["id"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise AAPExecutionError("AAP returned an invalid organization ID.") from exc


def _validate_labels(labels: list[str]) -> None:
    if len(labels) > MAX_LABELS:
        raise AAPInputError(f"Cannot process more than {MAX_LABELS} labels per job.")
    for label in labels:
        if (
            not label
            or len(label) > MAX_LABEL_LENGTH
            or "\x00" in label
            or not LABEL_NAME_PATTERN.fullmatch(label)
        ):
            raise AAPInputError(
                f"A label name is invalid; use up to {MAX_LABEL_LENGTH} letters, numbers, spaces, dots, "
                "underscores, or hyphens."
            )


async def _label_organization_id(
    client: httpx.AsyncClient,
    config: AAPJobTemplateInput,
    template_organization_id: Any,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> int:
    org_id = config.organization_id
    if org_id is None and config.organization_name:
        org_id = await _organization_id(
            client,
            config.organization_name,
            base_url,
            headers,
            basic_auth,
        )
    if org_id is None:
        if isinstance(template_organization_id, int) and template_organization_id > 0:
            org_id = template_organization_id
        else:
            raise AAPExecutionError(
                "The selected job template has no organization; labels cannot be resolved."
            )
    return org_id


async def _lookup_label_id(
    client: httpx.AsyncClient,
    label: str,
    organization_id: int,
    url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
    *,
    operation: str = "label lookup",
) -> int | None:
    response = await _request(
        client,
        "GET",
        url,
        headers=headers,
        basic_auth=basic_auth,
        operation=operation,
        params={"name": label, "page_size": "200"},
    )
    results = [
        item
        for item in _response_results(response, "labels")
        if item.get("organization") == organization_id
    ]
    if not results:
        return None
    try:
        return int(results[0]["id"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise AAPExecutionError("AAP returned an invalid label ID.") from exc


async def _create_label(
    client: httpx.AsyncClient,
    label: str,
    organization_id: int,
    url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> int:
    try:
        response = await _await_with_execution_deadline(
            client.post(
                url,
                json={"name": label, "organization": organization_id},
                headers=headers,
                auth=basic_auth or httpx.USE_CLIENT_DEFAULT,
                timeout=_request_timeout(client),
            )
        )
        if response.status_code == 409:
            label_id = await _lookup_label_id(
                client,
                label,
                organization_id,
                url,
                headers,
                basic_auth,
                operation="label lookup after conflict",
            )
            if label_id is None:
                raise AAPExecutionError(
                    f"AAP label '{label}' was not found after a concurrent creation."
                )
            return label_id
        if response.is_error:
            raise _status_error(response, "label creation")
        return int(response.json()["id"])
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise AAPExecutionError("AAP label creation timed out.", retryable=True) from exc
    except httpx.HTTPError as exc:
        raise AAPExecutionError(
            f"AAP label creation could not connect ({type(exc).__name__}).", retryable=True
        ) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise AAPExecutionError("AAP returned an invalid label creation response.") from exc


async def _resolve_label_id(
    client: httpx.AsyncClient,
    label: str,
    organization_id: int,
    url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> int:
    label_id = await _lookup_label_id(client, label, organization_id, url, headers, basic_auth)
    if label_id is not None:
        return label_id
    return await _create_label(client, label, organization_id, url, headers, basic_auth)


async def _resolve_labels(
    client: httpx.AsyncClient,
    labels: list[str],
    config: AAPJobTemplateInput,
    template_organization_id: Any,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> list[int]:
    _validate_labels(labels)
    org_id = await _label_organization_id(
        client, config, template_organization_id, base_url, headers, basic_auth
    )
    url = f"{base_url}/api/controller/v2/labels/"
    label_ids = []
    for label in labels:
        label_ids.append(await _resolve_label_id(client, label, org_id, url, headers, basic_auth))
    return label_ids


async def _find_token_job(
    client: httpx.AsyncClient,
    template_id: int,
    token: str,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> int | None:
    """Find the job created by this launch attempt, if AAP exposes it yet."""
    try:
        response = await _request(
            client,
            "GET",
            f"{base_url}/api/controller/v2/job_templates/{template_id}/jobs/",
            headers=headers,
            basic_auth=basic_auth,
            operation="job template launch reconciliation",
            params={"page_size": 100},
        )
        results = _response_results(response, "jobs")
    except (AAPExecutionError, httpx.HTTPError) as exc:
        raise AAPOutcomeUnknownError(
            "The AAP job launch response was lost and its reconciliation lookup failed."
        ) from exc

    matches: list[int] = []
    for item in results:
        extra_vars = item.get("extra_vars")
        if isinstance(extra_vars, str):
            try:
                extra_vars = json.loads(extra_vars)
            except ValueError:
                continue
        if isinstance(extra_vars, Mapping) and extra_vars.get(LAUNCH_TOKEN_EXTRA_VAR) == token:
            try:
                matches.append(int(item["id"]))
            except (KeyError, TypeError, ValueError, OverflowError):
                raise AAPOutcomeUnknownError(
                    "AAP returned an invalid job during launch reconciliation."
                )
    if len(matches) > 1:
        raise AAPOutcomeUnknownError(
            "AAP job launch reconciliation found multiple matching jobs."
        )
    return matches[0] if matches else None


async def _reconcile_launch(
    client: httpx.AsyncClient,
    template_id: int,
    token: str,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
    reason: str,
) -> int:
    adopted = await _find_token_job(
        client, template_id, token, base_url, headers, basic_auth
    )
    if adopted is None:
        raise AAPOutcomeUnknownError(
            f"The AAP job launch {reason}; no correlated job was found, and "
            "the job may still have been created."
        )
    return adopted


async def _launch_job(
    client: httpx.AsyncClient,
    config: AAPJobTemplateInput,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
    cancellation: Event | None = None,
    started: float | None = None,
) -> tuple[int, int]:
    if LAUNCH_TOKEN_EXTRA_VAR in config.extra_vars:
        raise AAPInputError(
            f"extra_vars must not use the reserved key '{LAUNCH_TOKEN_EXTRA_VAR}'."
        )
    organization = config.organization_id or config.organization_name
    if config.job_template_id is not None:
        template_id = config.job_template_id
    else:
        assert config.job_template_name and organization is not None
        template_id = await _with_resolution_retries(
            lambda: _lookup_by_name(
                client,
                config.job_template_name or "",
                organization,
                "job_templates",
                base_url,
                headers,
                basic_auth,
            ),
            "job template lookup",
        )

    inventory_id = config.inventory_id
    if inventory_id is None and config.inventory_name:
        assert organization is not None
        inventory_id = await _with_resolution_retries(
            lambda: _lookup_by_name(
                client,
                config.inventory_name or "",
                organization,
                "inventories",
                base_url,
                headers,
                basic_auth,
            ),
            "inventory lookup",
        )

    instance_group_id = config.instance_group_id
    if instance_group_id is None and config.instance_group_name:
        assert organization is not None
        instance_group_id = await _with_resolution_retries(
            lambda: _lookup_by_name(
                client,
                config.instance_group_name or "",
                organization,
                "instance_groups",
                base_url,
                headers,
                basic_auth,
            ),
            "instance group lookup",
        )

    details = await _with_resolution_retries(
        lambda: _template_details(client, template_id, base_url, headers, basic_auth),
        "job template detail lookup",
    )

    body: dict[str, Any] = {}
    if inventory_id is not None:
        body["inventory"] = inventory_id
    if instance_group_id is not None:
        body["instance_groups"] = [instance_group_id]
    fields = (
        ("job_credentials", "credentials"),
        ("extra_vars", "extra_vars"),
        ("limit", "limit"),
        ("tags", "job_tags"),
        ("skip_tags", "skip_tags"),
        ("verbosity", "verbosity"),
        ("job_type", "job_type"),
        ("forks", "forks"),
        ("job_slicing", "job_slice_count"),
        ("diff_mode", "diff_mode"),
    )
    for input_name, api_name in fields:
        value = getattr(config, input_name)
        include_optional = input_name == "verbosity" or (
            input_name == "diff_mode" and value is not None
        )
        if include_optional or value:
            body[api_name] = value
    if config.labels:
        body["labels"] = await _with_resolution_retries(
            lambda: _resolve_labels(
                client,
                config.labels or [],
                config,
                details.get("organization"),
                base_url,
                headers,
                basic_auth,
            ),
            "label resolution",
        )

    # Lookups and label creation can take time. Honor cancellation immediately
    # before the non-idempotent launch request so no job starts after a stop.
    if cancellation is not None and cancellation.is_set():
        raise AAPCancelledError("AAP job execution was cancelled before launch.")
    if started is not None and time.monotonic() - started >= config.timeout_seconds:
        raise AAPTimeoutError(
            "AAP job execution timed out during pre-launch resolution; the job was not launched."
        )

    token: str | None = None
    if details.get("ask_variables_on_launch") is True:
        token = uuid.uuid4().hex
        body["extra_vars"] = {**config.extra_vars, LAUNCH_TOKEN_EXTRA_VAR: token}

    try:
        response = await _request(
            client,
            "POST",
            f"{base_url}/api/controller/v2/job_templates/{template_id}/launch/",
            headers=headers,
            basic_auth=basic_auth,
            operation="job template launch",
            # 429 is a definite pre-acceptance rejection; 5xx is uncertain.
            retryable_status_codes=_RETRYABLE_LAUNCH_STATUS,
            timeout=(
                max(config.timeout_seconds - (time.monotonic() - started), 0.001)
                if started is not None
                else None
            ),
            json=body,
        )
    except AAPOutcomeUnknownError as exc:
        if token is None:
            raise
        job_id = await _reconcile_launch(
            client, template_id, token, base_url, headers, basic_auth, "response was lost"
        )
        return job_id, template_id
    try:
        job_id = int(response.json()["id"])
    except (KeyError, TypeError, ValueError) as exc:
        if token is not None:
            job_id = await _reconcile_launch(
                client,
                template_id,
                token,
                base_url,
                headers,
                basic_auth,
                "returned an invalid response",
            )
            return job_id, template_id
        raise AAPOutcomeUnknownError(
            "AAP accepted the job launch but returned an invalid response; the job may be running."
        ) from exc
    return job_id, template_id


async def _poll_job(
    client: httpx.AsyncClient,
    job_id: int,
    config: AAPJobTemplateInput,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
    cancellation: Event | None,
    started: float,
) -> dict[str, Any]:
    status_url = f"{base_url}/api/controller/v2/jobs/{job_id}/"
    consecutive_errors = 0
    last_error: AAPExecutionError | None = None
    while True:
        if cancellation and cancellation.is_set():
            await _request_job_cancellation(client, job_id, base_url, headers, basic_auth)
            raise AAPCancelledError(
                f"AAP job {job_id} cancellation was requested; the step is cancelled."
            )
        _raise_if_poll_timed_out(job_id, config, started, last_error)
        remaining = config.timeout_seconds - (time.monotonic() - started)
        try:
            async with asyncio.timeout(max(remaining, 0.001)):
                data, is_terminal = await _read_job_status(
                    client,
                    job_id,
                    status_url,
                    headers=headers,
                    basic_auth=basic_auth,
                    timeout=remaining,
                )
            if is_terminal:
                return data
            consecutive_errors = 0
            last_error = None
        except TimeoutError as exc:
            _raise_if_poll_timed_out(job_id, config, started, last_error)
            raise AAPTimeoutError(
                f"AAP job {job_id} timed out after {config.timeout_seconds} seconds."
            ) from exc
        except AAPExecutionError as exc:
            if isinstance(exc, AAPCancelledError):
                raise
            if not exc.retryable:
                raise
            consecutive_errors += 1
            last_error = exc
            if consecutive_errors >= MAX_CONSECUTIVE_POLL_ERRORS:
                raise AAPOutcomeUnknownError(
                    f"AAP job {job_id} was launched, but its outcome is unknown after "
                    f"{consecutive_errors} consecutive status polling failures."
                ) from exc
        await _wait_for_next_poll(
            config,
            started,
            cancellation,
        )


async def _request_job_cancellation(
    client: httpx.AsyncClient,
    job_id: int,
    base_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
) -> None:
    try:
        response = await _await_with_execution_deadline(
            client.post(
                f"{base_url}/api/controller/v2/jobs/{job_id}/cancel/",
                headers=headers,
                auth=basic_auth or httpx.USE_CLIENT_DEFAULT,
                timeout=_request_timeout(client),
            )
        )
    except (httpx.HTTPError, TimeoutError) as exc:
        logger.warning("Best-effort AAP job cancel request failed (job_id=%s): %s", job_id, type(exc).__name__)
        return
    if not response.is_success:
        logger.warning(
            "Best-effort AAP job cancel request was rejected (job_id=%s, status=%s)",
            job_id,
            response.status_code,
        )


def _raise_if_poll_timed_out(
    job_id: int,
    config: AAPJobTemplateInput,
    started: float,
    last_error: AAPExecutionError | None,
) -> None:
    if time.monotonic() - started < config.timeout_seconds:
        return
    if last_error is not None:
        raise AAPOutcomeUnknownError(
            f"AAP job {job_id} was launched but polling failed repeatedly until timeout "
            f"({config.timeout_seconds}s)."
        ) from last_error
    raise AAPTimeoutError(f"AAP job {job_id} timed out after {config.timeout_seconds} seconds.")


async def _read_job_status(
    client: httpx.AsyncClient,
    job_id: int,
    status_url: str,
    headers: dict[str, str],
    basic_auth: httpx.BasicAuth | None,
    timeout: float,
) -> tuple[dict[str, Any], bool]:
    response = await _request(
        client,
        "GET",
        status_url,
        headers=headers,
        basic_auth=basic_auth,
        operation=f"job {job_id} status poll",
        retryable_network_error=True,
        timeout=timeout,
    )
    try:
        data = response.json()
        if not isinstance(data, dict):
            raise AAPExecutionError(f"AAP returned an invalid status response for job {job_id}.")
        status = data["status"]
        if not isinstance(status, str):
            raise AAPExecutionError(f"AAP returned an invalid status for job {job_id}.")
    except (ValueError, KeyError, TypeError) as exc:
        raise AAPExecutionError(
            f"AAP returned an invalid status response for job {job_id}."
        ) from exc
    return data, status.lower() in _TERMINAL_STATUSES


async def _wait_for_next_poll(
    config: AAPJobTemplateInput,
    started: float,
    cancellation: Event | None,
) -> None:
    # Poll in short intervals so cancellation is observed promptly.
    remaining = config.timeout_seconds - (time.monotonic() - started)
    wait_until = min(POLL_INTERVAL_SECONDS, remaining)
    waited = 0.0
    while waited < wait_until and not (cancellation and cancellation.is_set()):
        interval = min(0.25, wait_until - waited)
        await asyncio.sleep(interval)
        waited += interval


async def _execute(
    config: AAPJobTemplateInput,
    connection: AapResolvedAuth,
    cancellation: Event | None,
    partial_result_reporter: Callable[[Mapping[str, Any]], None] | None,
) -> AAPJobTemplateOutput:
    base_url = connection.base_url
    verify = _http_verify(connection)
    headers = connection.auth_headers
    basic_auth = httpx.BasicAuth(*connection.basic_auth) if connection.basic_auth else None
    timeout = httpx.Timeout(30.0, connect=10.0)
    execution_started = time.monotonic()
    deadline_token = _EXECUTION_DEADLINE.set(execution_started + config.timeout_seconds)
    try:
        async with httpx.AsyncClient(verify=verify, timeout=timeout, trust_env=False) as client:
            job_id, _template_id = await _launch_job(
                client,
                config,
                base_url,
                headers,
                basic_auth,
                cancellation,
                execution_started,
            )
            job_url = f"{base_url}/execution/jobs/playbook/{job_id}/output"
            if partial_result_reporter is not None:
                partial_result_reporter(
                    {"status": "running", "job_id": job_id, "job_url": job_url}
                )
            if time.monotonic() >= execution_started + config.timeout_seconds:
                raise AAPOutcomeUnknownError(
                    f"AAP job {job_id} launched successfully but the execution budget "
                    "expired before observation could start; the job may still be running."
                )
            job_data = await _poll_job(
                client,
                job_id,
                config,
                base_url,
                headers,
                basic_auth,
                cancellation,
                execution_started,
            )
    except AAPExecutionError:
        raise
    except httpx.HTTPError as exc:
        raise AAPExecutionError(f"AAP request failed ({type(exc).__name__}).") from exc
    finally:
        _EXECUTION_DEADLINE.reset(deadline_token)

    final_status = str(job_data.get("status", "error")).lower()
    artifacts = job_data.get("artifacts")
    created = job_data.get("created")
    started_timestamp = job_data.get("started")
    finished = job_data.get("finished")
    succeeded = final_status.lower() == "successful"
    error = None
    if not succeeded:
        error = (
            f"AAP job {job_id} failed with status: {final_status}. "
            f"Controller output: {job_url}"
        )
    output = AAPJobTemplateOutput(
        status="completed" if succeeded else "failed",
        job_id=job_id,
        job_url=job_url,
        job_status=final_status,
        artifacts=artifacts if isinstance(artifacts, dict) else {},
        created=created if isinstance(created, str) else "",
        started=started_timestamp if isinstance(started_timestamp, str) else "",
        finished=finished if isinstance(finished, str) else "",
        error=error,
    )
    return ensure_result_size(output, "AAP job result")


def execute_aap_job_template(
    config: AAPJobTemplateInput,
    connection: AapResolvedAuth,
    cancellation: Event | None = None,
    *,
    partial_result_reporter: Callable[[Mapping[str, Any]], None] | None = None,
) -> AAPJobTemplateOutput:
    """Run the async launch-and-poll sequence from the SDK's sync hook."""
    if cancellation is not None and cancellation.is_set():
        raise AAPCancelledError("AAP job execution was cancelled before starting.")
    return asyncio.run(
        _execute(config, connection, cancellation, partial_result_reporter)
    )
