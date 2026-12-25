"""AAP Workflow execution logic: resolve, launch, and observe the parent job.

Mirrors the in-process adapter (``aap_workflow_job_template_activity.py`` and
``aap_common.py``) with the failure semantics recorded in the plan:

- Template/inventory/label resolution happens before launch; connection loss
  or a retryable HTTP status **before** the launch POST is sent maps to
  ``UPSTREAM_TRANSIENT`` (retryable, bounded internal retries).
- Anything after the launch POST is sent is non-retryable: a lost or
  ambiguous (5xx) launch response is reconciled through a per-attempt
  correlation token carried in a reserved ``extra_vars`` key — workflow jobs
  for the template carrying the token are adopted in any state (terminal
  included), never re-launched. A reconciliation that finds no correlated job
  is ``OUTCOME_UNKNOWN``: an empty lookup is not proof the launch did not
  happen (the job may not be visible to the list endpoint yet), and the v2
  launch API offers no idempotency mechanism, so a second POST could
  duplicate the workflow. AO's ``reconciliation_required`` path owns the
  follow-up.
- Only the parent workflow job is polled; the parent's terminal status is the
  step's terminal status. Poll-time 429/500/502/503/504 and connection errors
  retry inside the loop with a bounded consecutive-error cap.
- A parent that reaches a failure status is a completed observation, returned
  as the failed branch of the result union (recorded decision for AAP-98908:
  the SDK ABI cannot attach the preserved output fields to a ``StepFailure``,
  so AO maps ``status == "failed"`` to node failure).
- Cancellation requests a best-effort AAP cancel and reports ``CANCELLED``;
  it never claims the workflow or its children have stopped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import uuid
from collections.abc import Awaitable, Callable, Mapping
from threading import Event
from time import monotonic
from typing import Any

import httpx
from syntara_aap_common import (
    LABEL_NAME_PATTERN,
    LAUNCH_TOKEN_EXTRA_VAR,
    MAX_CONSECUTIVE_POLL_ERRORS,
    MAX_RESOLUTION_ATTEMPTS,
    POLL_INTERVAL_SECONDS,
    RESOLUTION_BACKOFF_SECONDS,
    build_http_verify,
)
from syntara_aap_common import (
    MAX_LABEL_LENGTH as MAX_LABEL_NAME_LENGTH,
)
from syntara_aap_common import (
    MAX_LABELS as MAX_LABELS_PER_WORKFLOW,
)
from syntara_plugin.runtime import ContainerInvocationError, FailureCode

from ._auth import AapResolvedAuth
from ._models import AapWfInput, AapWfOutput
from ._result import bound_result_size, build_workflow_job_url

logger = logging.getLogger(__name__)

AAP_API_PREFIX = "/api/controller/v2"

# Implementation settings (not author inputs — plan Step 3).
DEFAULT_TIMEOUT_SECONDS = 3600  # matches the adapter's engine-timeout default
HTTP_TIMEOUT = httpx.Timeout(30.0, connect=10.0)  # matches the adapter's client

# AAP terminal statuses (AAPJobTerminalStatus in aap_common.py).
TERMINAL_STATUSES = frozenset({"successful", "failed", "error", "canceled"})
FAILURE_STATUSES = frozenset({"failed", "error", "canceled"})

# Launch-phase retryable statuses (DEFAULT_RETRYABLE_ERROR_CODES — excludes 500:
# a launch 500 may be a real rejection). Poll-phase adds 500 (idempotent GET).
LAUNCH_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
TRANSIENT_POLL_STATUSES = LAUNCH_RETRYABLE_STATUSES | {500}

# Uncertain-launch reconciliation (plan Step 5): each launch carries a unique
# correlation token in a reserved extra_vars key. A lost or ambiguous (5xx)
# launch response is reconciled by looking up workflow jobs for the template
# that carry the token, in any state. Adopting "any running job for this
# template" is forbidden — it can bind another author's run. A launch is
# never re-POSTed: the v2 launch API has no idempotency mechanism, so a
# second POST could duplicate the workflow.
# A received 5xx does not prove the launch was rejected — a proxy can time
# out after AAP accepted and created the job — so these statuses are
# reconciled like a lost response. 429 is a throttle before acceptance and
# stays REMOTE_REJECTED.
AMBIGUOUS_LAUNCH_STATUSES = frozenset({500, 502, 503, 504})


def _failure(
    code: FailureCode,
    message: str,
    *,
    retryable: bool = False,
    outcome: str = "not_completed",
) -> ContainerInvocationError:
    return ContainerInvocationError(code, message, retryable=retryable, outcome=outcome)


def _map_status_error(status_code: int, what: str) -> ContainerInvocationError:
    """Map an HTTP status from an authenticated AAP call that produced no job id."""
    if status_code == 401:
        return _failure(FailureCode.AUTHENTICATION_FAILED, f"{what}: HTTP 401.")
    if status_code == 403:
        return _failure(FailureCode.AUTHORIZATION_FAILED, f"{what}: HTTP 403.")
    if status_code == 404:
        return _failure(FailureCode.NOT_FOUND, f"{what}: HTTP 404.")
    return _failure(FailureCode.REMOTE_REJECTED, f"{what}: HTTP {status_code}.")


def _http_verify(connection: AapResolvedAuth) -> bool | ssl.SSLContext:
    """Build httpx's verify parameter, matching the adapter's tls_utils.

    httpx accepts a path (not PEM content) for custom CAs, so a custom CA is
    loaded into an ssl.SSLContext via cadata, as ``build_integration_httpx_verify``
    does in the in-process adapter.
    """
    return build_http_verify(connection)


def _budget_timeout(deadline: float) -> httpx.Timeout:
    """Bound a single request by the remaining execution budget.

    The client's 30-second read timeout applies only when more budget remains;
    a request that would outlive the budget fails as an ``httpx`` timeout and
    flows into the existing transient/uncertainty handling instead of blocking
    the step past its declared limit.
    """
    remaining = deadline - monotonic()
    read = min(HTTP_TIMEOUT.read or 30.0, max(remaining, 0.001))
    connect = min(HTTP_TIMEOUT.connect or 10.0, max(remaining, 0.001))
    return httpx.Timeout(read, connect=connect)


class _AapClient:
    """Thin httpx wrapper carrying auth, TLS, the endpoint, and the budget."""

    def __init__(
        self, client: httpx.AsyncClient, connection: AapResolvedAuth, deadline: float
    ) -> None:
        self._client = client
        self._connection = connection
        self._deadline = deadline
        self._basic_auth = (
            httpx.BasicAuth(*connection.basic_auth) if connection.basic_auth else None
        )

    @property
    def deadline(self) -> float:
        return self._deadline

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = f"{self._connection.base_url}{path}"
        try:
            async with asyncio.timeout(max(self._deadline - monotonic(), 0.001)):
                return await self._client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=self._connection.auth_headers,
                    auth=self._basic_auth or httpx.USE_CLIENT_DEFAULT,
                    timeout=_budget_timeout(self._deadline),
                )
        except TimeoutError as exc:
            raise httpx.ReadTimeout(
                "AAP request exceeded the step execution deadline.",
                request=httpx.Request(method, url),
            ) from exc

    async def get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        return await self._request("GET", path, params=params)

    async def post(self, path: str, json_body: dict[str, Any] | None = None) -> httpx.Response:
        return await self._request("POST", path, json_body=json_body)


def _cancelled(cancellation: Event | None) -> bool:
    return cancellation is not None and cancellation.is_set()


def _organization_filter(organization: str | int) -> dict[str, Any]:
    """Build the organization query filter; an ID takes precedence over a name."""
    if isinstance(organization, int):
        return {"organization": organization}
    return {"organization__name": organization}


def _describe_organization(organization: str | int) -> str:
    return (
        f"organization '{organization}'"
        if isinstance(organization, str)
        else f"organization {organization}"
    )


def _response_results(
    response: httpx.Response,
    what: str,
    *,
    failure_code: FailureCode = FailureCode.UPSTREAM_TRANSIENT,
    retryable: bool = True,
) -> list[Mapping[str, Any]]:
    try:
        payload = response.json()
        if not isinstance(payload, Mapping):
            raise TypeError
        results = payload.get("results", [])
        if not isinstance(results, list) or any(not isinstance(item, Mapping) for item in results):
            raise TypeError
        return results
    except (ValueError, TypeError, AttributeError):
        raise _failure(
            failure_code,
            f"{what} returned invalid data.",
            retryable=retryable,
            outcome="not_started"
            if failure_code != FailureCode.OUTCOME_UNKNOWN
            else "not_completed",
        ) from None


async def _lookup_single(
    aap: _AapClient,
    resource_path: str,
    name: str,
    organization: str | int,
    display: str,
) -> int:
    """Resolve a resource by name + organization, requiring exactly one match."""
    response = await aap.get(
        f"{AAP_API_PREFIX}/{resource_path}/",
        {"name": name, **_organization_filter(organization)},
    )
    if response.status_code in (401, 403, 404):
        raise _map_status_error(response.status_code, f"{display} lookup")
    if response.status_code in LAUNCH_RETRYABLE_STATUSES or response.status_code >= 500:
        # Pre-launch read; safe to surface as transient for the retry wrapper.
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            f"{display} lookup failed: HTTP {response.status_code}.",
            retryable=True,
        )
    results = _response_results(response, f"{display} lookup")
    if not results:
        raise _failure(
            FailureCode.NOT_FOUND,
            f"{display} '{name}' not found in {_describe_organization(organization)}.",
            outcome="not_started",
        )
    if len(results) > 1:
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"Multiple {display}s named '{name}' found in {_describe_organization(organization)}.",
            outcome="not_started",
        )
    try:
        return int(results[0]["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"{display} lookup returned an invalid resource ID.",
            outcome="not_started",
        ) from exc


def _resolution_timeout(what: str) -> ContainerInvocationError:
    return _failure(
        FailureCode.TIMEOUT,
        f"The AAP workflow step timed out during {what}; the workflow was not launched.",
        outcome="not_started",
    )


def _raise_if_resolution_expired(
    deadline: float, what: str, last_error: ContainerInvocationError | None
) -> None:
    if monotonic() >= deadline:
        raise _resolution_timeout(what) from last_error


def _resolution_retry_delay(
    deadline: float, what: str, last_error: ContainerInvocationError | None
) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _resolution_timeout(what) from last_error
    return min(RESOLUTION_BACKOFF_SECONDS, remaining)


async def _with_resolution_retries[T](
    operation: Callable[[], Awaitable[T]], what: str, deadline: float
) -> T:
    """Retry pre-launch reads on transient failures (connection loss included)."""
    last_error: ContainerInvocationError | None = None
    for attempt in range(MAX_RESOLUTION_ATTEMPTS):
        _raise_if_resolution_expired(deadline, what, last_error)
        try:
            return await operation()
        except httpx.HTTPError as exc:
            last_error = _failure(
                FailureCode.UPSTREAM_TRANSIENT,
                f"{what} failed to connect: {type(exc).__name__}.",
                retryable=True,
            )
        except ContainerInvocationError as exc:
            if not exc.retryable:
                raise
            last_error = exc
        logger.info(
            "%s failed transiently, retrying (attempt=%s): %s: %s",
            what,
            attempt + 1,
            type(last_error).__name__ if last_error else "unknown",
            str(last_error)[:200] if last_error else "",
        )
        await asyncio.sleep(_resolution_retry_delay(deadline, what, last_error))
    _raise_if_resolution_expired(deadline, what, last_error)
    raise _failure(
        FailureCode.UPSTREAM_TRANSIENT,
        f"{what} failed after {MAX_RESOLUTION_ATTEMPTS} attempts.",
        retryable=True,
    ) from last_error


async def _resolve_template_id(aap: _AapClient, inputs: AapWfInput) -> int:
    if inputs.workflow_job_template_id is not None:
        return inputs.workflow_job_template_id
    return await _with_resolution_retries(
        lambda: _lookup_single(
            aap,
            "workflow_job_templates",
            inputs.workflow_job_template_name or "",
            _organization_selector(inputs),
            "workflow job template",
        ),
        "workflow job template lookup",
        aap.deadline,
    )


async def _resolve_inventory_id(aap: _AapClient, inputs: AapWfInput) -> int | None:
    if inputs.inventory_id is not None:
        return inputs.inventory_id
    if inputs.inventory_name is not None:
        return await _with_resolution_retries(
            lambda: _lookup_single(
                aap,
                "inventories",
                inputs.inventory_name or "",
                _organization_selector(inputs),
                "inventory",
            ),
            "inventory lookup",
            aap.deadline,
        )
    return None


def _organization_selector(inputs: AapWfInput) -> str | int:
    """The effective organization selector; an ID takes precedence over a name."""
    if inputs.organization_id is not None:
        return inputs.organization_id
    return inputs.organization_name or ""


def _validate_labels(labels: list[str]) -> None:
    if len(labels) > MAX_LABELS_PER_WORKFLOW:
        raise _failure(
            FailureCode.INVALID_INPUT,
            f"Cannot process more than {MAX_LABELS_PER_WORKFLOW} labels per workflow.",
            outcome="not_started",
        )
    for name in labels:
        if "\x00" in name:
            raise _failure(
                FailureCode.INVALID_INPUT,
                "Label names must not contain null bytes.",
                outcome="not_started",
            )
        if len(name) > MAX_LABEL_NAME_LENGTH:
            raise _failure(
                FailureCode.INVALID_INPUT,
                f"Label name exceeds {MAX_LABEL_NAME_LENGTH} characters.",
                outcome="not_started",
            )
        if not LABEL_NAME_PATTERN.fullmatch(name):
            raise _failure(
                FailureCode.INVALID_INPUT,
                "Label names may only contain letters, digits, spaces, ._-",
                outcome="not_started",
            )


async def _resolve_organization_id(aap: _AapClient, inputs: AapWfInput) -> int:
    if inputs.organization_id is not None:
        return inputs.organization_id
    response = await aap.get(f"{AAP_API_PREFIX}/organizations/", {"name": inputs.organization_name})
    if response.status_code in (401, 403, 404):
        raise _map_status_error(response.status_code, "organization lookup")
    if response.status_code in LAUNCH_RETRYABLE_STATUSES or response.status_code >= 500:
        # Classify transient failures before parsing the body so the resolution
        # retry wrapper retries an AAP outage instead of reporting NOT_FOUND.
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            f"Organization lookup failed: HTTP {response.status_code}.",
            retryable=True,
        )
    results = _response_results(response, "Organization lookup")
    if not results:
        raise _failure(
            FailureCode.NOT_FOUND,
            f"Organization '{inputs.organization_name}' not found.",
            outcome="not_started",
        )
    if len(results) != 1:
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"Multiple organizations named '{inputs.organization_name}' were found.",
            outcome="not_started",
        )
    try:
        return int(results[0]["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            "Organization lookup returned an invalid organization ID.",
            outcome="not_started",
        ) from exc


async def _lookup_label_results(aap: _AapClient, name: str, org_id: int) -> list[Mapping[str, Any]]:
    response = await aap.get(f"{AAP_API_PREFIX}/labels/", {"name": name, "organization": org_id})
    if response.status_code in (401, 403, 404):
        raise _map_status_error(response.status_code, f"label '{name}' lookup")
    if response.status_code >= 400:
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            f"Label '{name}' lookup failed: HTTP {response.status_code}.",
            retryable=True,
        )
    return _response_results(response, "Label lookup")


def _existing_label_id(name: str, results: list[Mapping[str, Any]]) -> int:
    try:
        return int(results[0]["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"Label '{name}' lookup returned an invalid label ID.",
            outcome="not_started",
        ) from exc


async def _resolve_label_creation_conflict(aap: _AapClient, name: str, org_id: int) -> int:
    retry = await aap.get(f"{AAP_API_PREFIX}/labels/", {"name": name, "organization": org_id})
    if retry.status_code in LAUNCH_RETRYABLE_STATUSES or retry.status_code >= 500:
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            f"Label '{name}' lookup after a creation conflict failed: HTTP {retry.status_code}.",
            retryable=True,
        )
    results = (
        _response_results(retry, "Label lookup after a creation conflict")
        if retry.status_code == 200
        else []
    )
    if not results:
        raise _failure(FailureCode.REMOTE_REJECTED, f"Label '{name}' creation conflicted.")
    return int(results[0]["id"])


async def _create_label(aap: _AapClient, name: str, org_id: int) -> int:
    create = await aap.post(f"{AAP_API_PREFIX}/labels/", {"name": name, "organization": org_id})
    if create.status_code == 409:
        return await _resolve_label_creation_conflict(aap, name, org_id)
    if create.status_code == 429 or create.status_code >= 500:
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            f"Label '{name}' creation failed: HTTP {create.status_code}.",
            retryable=True,
        )
    if create.status_code not in (200, 201):
        raise _map_status_error(create.status_code, f"label '{name}' creation")
    try:
        return int(create.json()["id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"Label '{name}' creation returned an invalid label ID.",
            outcome="not_started",
        ) from exc


async def _resolve_label_id(aap: _AapClient, name: str, org_id: int) -> int:
    """Return one label id, creating the label when AAP does not have it yet."""
    results = await _lookup_label_results(aap, name, org_id)
    if results:
        return _existing_label_id(name, results)
    # Label does not exist — create it (AAP's on-launch behavior).
    return await _create_label(aap, name, org_id)


async def _template_details(aap: _AapClient, template_id: int) -> Mapping[str, Any]:
    """Read template settings needed before launch."""
    response = await aap.get(f"{AAP_API_PREFIX}/workflow_job_templates/{template_id}/")
    if response.status_code in (401, 403, 404):
        raise _map_status_error(response.status_code, "workflow job template detail")
    if response.status_code in LAUNCH_RETRYABLE_STATUSES or response.status_code >= 500:
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            f"Workflow job template detail lookup failed: HTTP {response.status_code}.",
            retryable=True,
        )
    try:
        details = response.json()
    except ValueError:
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            "Workflow job template detail lookup returned invalid data.",
            retryable=True,
        ) from None
    if not isinstance(details, Mapping):
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"Workflow job template {template_id} returned invalid detail data.",
            outcome="not_started",
        )
    return details


async def _template_organization_id(aap: _AapClient, template_id: int) -> int:
    """Derive the label organization from the selected template's detail."""
    details = await _template_details(aap, template_id)
    organization = details.get("organization")
    if not isinstance(organization, int):
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"Workflow job template {template_id} has no organization; "
            "labels cannot be resolved for it.",
            outcome="not_started",
        )
    return organization


async def _resolve_label_ids(aap: _AapClient, inputs: AapWfInput, template_id: int) -> list[int]:
    """Resolve label names to IDs, creating missing labels (adapter behavior).

    Labels are organization-scoped. An explicit organization selector wins;
    template-ID-only inputs derive the organization from the selected
    template so multi-organization instances do not fail with an unfiltered
    (and therefore ambiguous) organization lookup.
    """
    _validate_labels(inputs.labels)
    if not inputs.labels:
        return []
    if inputs.organization_id is not None or inputs.organization_name is not None:
        org_id = await _with_resolution_retries(
            lambda: _resolve_organization_id(aap, inputs), "organization lookup", aap.deadline
        )
    else:
        org_id = await _with_resolution_retries(
            lambda: _template_organization_id(aap, template_id),
            "workflow job template detail lookup",
            aap.deadline,
        )
    label_ids: list[int] = []
    for name in inputs.labels:
        label_ids.append(await _resolve_label_id(aap, name, org_id))
    return label_ids


def _build_launch_body(inputs: AapWfInput, inventory_id: int | None) -> dict[str, Any]:
    """Build the launch body, matching the adapter's _LAUNCH_BODY_FIELDS."""
    body: dict[str, Any] = {}
    if inventory_id is not None:
        body["inventory"] = inventory_id
    # Truthiness skips None/[]/{}/"" — same as the adapter.
    if inputs.extra_vars:
        body["extra_vars"] = inputs.extra_vars
    if inputs.limit:
        body["limit"] = inputs.limit
    if inputs.scm_branch:
        body["scm_branch"] = inputs.scm_branch
    if inputs.tags:
        body["job_tags"] = inputs.tags  # AAP expects job_tags, not tags
    if inputs.skip_tags:
        body["skip_tags"] = inputs.skip_tags
    return body


async def _find_token_job(aap: _AapClient, template_id: int, token: str) -> int | None:
    """Look up workflow jobs for the template carrying this attempt's token.

    Returns the job id when exactly one match exists. The correlation token is
    unique per launch attempt, so a token match is proof of our launch in any
    state — including a job that already reached a terminal status before the
    lost response was reconciled; adopting it yields its terminal result
    instead of relaunching. Never matches on status alone — adopting "any
    running job for this template" could bind another author's run. Returns
    ``None`` when no match exists. Raises ``OUTCOME_UNKNOWN`` when the lookup
    itself fails or is ambiguous.
    """
    lookup_url = f"{AAP_API_PREFIX}/workflow_job_templates/{template_id}/jobs/"
    try:
        response = await aap.get(lookup_url, {"page_size": 100})
    except httpx.HTTPError as exc:
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            "The AAP workflow launch response was lost and the reconciliation lookup failed.",
        ) from exc
    if response.status_code != 200:
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            "The AAP workflow launch response was lost and the reconciliation "
            f"lookup failed: HTTP {response.status_code}.",
        )
    results = _response_results(
        response,
        "The AAP workflow launch reconciliation lookup",
        failure_code=FailureCode.OUTCOME_UNKNOWN,
        retryable=False,
    )

    matches: list[int] = []
    try:
        for job in results:
            extra_vars = job.get("extra_vars")
            if isinstance(extra_vars, str):
                try:
                    extra_vars = json.loads(extra_vars)
                except ValueError:
                    continue
            if isinstance(extra_vars, dict) and extra_vars.get(LAUNCH_TOKEN_EXTRA_VAR) == token:
                matches.append(int(job["id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            "AAP returned an invalid job during launch reconciliation.",
        ) from exc
    if not matches:
        return None
    if len(matches) > 1:
        # A unique token cannot legitimately match twice — ambiguous state.
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            "The AAP workflow launch reconciliation found multiple matching jobs.",
        )
    return matches[0]


async def _reconcile_launch(aap: _AapClient, template_id: int, token: str, what: str) -> int:
    """Resolve an uncertain launch through the correlation token.

    Adopts the correlated job when the lookup finds one; otherwise raises
    ``OUTCOME_UNKNOWN`` — an empty lookup is not proof the launch did not
    happen (the job may not be visible to the list endpoint yet), and a
    second POST could duplicate the workflow.
    """
    adopted = await _find_token_job(aap, template_id, token)
    if adopted is not None:
        logger.info(
            "Adopted correlated AAP workflow job after %s (template_id=%s, job_id=%s)",
            what,
            template_id,
            adopted,
        )
        return adopted
    raise _failure(
        FailureCode.OUTCOME_UNKNOWN,
        f"The AAP workflow launch request was {what}, and no correlated "
        "workflow job was found; the workflow may still have been created.",
    )


async def _launch_attempt(
    aap: _AapClient,
    launch_url: str,
    body: dict[str, Any],
    template_id: int,
    token: str | None,
) -> int:
    """POST one launch attempt. Never re-POSTs after an uncertain outcome."""
    try:
        response = await aap.post(launch_url, body)
    except httpx.ConnectError as exc:
        # The connection was never established — the POST was not delivered.
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            "Failed to connect to AAP for the workflow launch.",
            retryable=True,
        ) from exc
    except httpx.HTTPError:
        # The POST may have been sent. Reconcile only when the template accepts
        # the internal extra-var; never blindly re-POST.
        if token is not None:
            return await _reconcile_launch(
                aap, template_id, token, "sent but its response was lost"
            )
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            "The AAP workflow launch response was lost; the workflow may have been created.",
        ) from None

    if response.status_code in AMBIGUOUS_LAUNCH_STATUSES:
        # A received 5xx does not prove rejection — a proxy can time out after
        # AAP accepted and created the job. Reconcile like a lost response.
        if token is not None:
            return await _reconcile_launch(
                aap, template_id, token, f"returned ambiguous HTTP {response.status_code}"
            )
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            "AAP returned an ambiguous response to the workflow launch; "
            "the workflow may have been created.",
        )
    if response.status_code == 429:
        # AAP rejected the request before creating a workflow; retry is safe.
        raise _failure(
            FailureCode.UPSTREAM_TRANSIENT,
            "Workflow job template launch rejected: HTTP 429.",
            retryable=True,
        )
    if response.status_code >= 400:
        raise _map_status_error(response.status_code, "workflow job template launch")
    try:
        job_id = int(response.json()["id"])
    except (ValueError, KeyError, TypeError) as exc:
        if token is not None:
            return await _reconcile_launch(aap, template_id, token, "returned an invalid response")
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            "AAP accepted the workflow launch but returned no usable job id.",
        ) from exc
    logger.info(
        "Launched AAP workflow job template (template_id=%s, job_id=%s)", template_id, job_id
    )
    return job_id


async def _launch(
    aap: _AapClient,
    inputs: AapWfInput,
    cancellation: Event | None,
    deadline: float,
) -> tuple[int, int]:
    """Resolve overrides and launch. Returns (job_id, template_id).

    The ``deadline`` covers the whole launch-and-observe budget; it is checked
    immediately before every launch POST so a timeout that expires during
    pre-launch resolution never starts an AAP workflow. Cancellation is
    likewise re-checked before every POST.
    """
    if _cancelled(cancellation):
        raise _failure(
            FailureCode.CANCELLED,
            "The AAP workflow step was cancelled before launching.",
            outcome="not_started",
        )
    if LAUNCH_TOKEN_EXTRA_VAR in inputs.extra_vars:
        raise _failure(
            FailureCode.INVALID_INPUT,
            f"extra_vars must not use the reserved key '{LAUNCH_TOKEN_EXTRA_VAR}'.",
            outcome="not_started",
        )
    template_id = await _resolve_template_id(aap, inputs)
    inventory_id = await _resolve_inventory_id(aap, inputs)
    label_ids = await _with_resolution_retries(
        lambda: _resolve_label_ids(aap, inputs, template_id), "label resolution", deadline
    )
    details = await _with_resolution_retries(
        lambda: _template_details(aap, template_id),
        "workflow job template detail lookup",
        deadline,
    )

    body = _build_launch_body(inputs, inventory_id)
    if label_ids:
        body["labels"] = label_ids
    merged_extra_vars = dict(body.get("extra_vars") or {})
    launch_url = f"{AAP_API_PREFIX}/workflow_job_templates/{template_id}/launch/"

    # Re-check immediately before the launch POST: a cancellation or an
    # expired budget that arrived during resolution must not launch.
    if _cancelled(cancellation):
        raise _failure(
            FailureCode.CANCELLED,
            "The AAP workflow step was cancelled before launching.",
            outcome="not_started",
        )
    if monotonic() >= deadline:
        raise _failure(
            FailureCode.TIMEOUT,
            "The AAP workflow step did not launch before the timeout expired "
            "during pre-launch resolution.",
            outcome="not_started",
        )
    # Arbitrary launch extra_vars require Prompt on Launch. Do not break
    # templates that accept only their configured variables; use correlation
    # recovery when the template advertises the prompt capability.
    accepts_extra_vars = details.get("ask_variables_on_launch") is True
    token = uuid.uuid4().hex if accepts_extra_vars else None
    if token is not None:
        body["extra_vars"] = {**merged_extra_vars, LAUNCH_TOKEN_EXTRA_VAR: token}
    job_id = await _launch_attempt(aap, launch_url, body, template_id, token)
    return job_id, template_id


async def _cancel_workflow_job(aap: _AapClient, job_id: int) -> None:
    """Best-effort cancel; failures never change the CANCELLED outcome."""
    try:
        await aap.post(f"{AAP_API_PREFIX}/workflow_jobs/{job_id}/cancel/")
    except httpx.HTTPError:
        logger.warning("Best-effort AAP cancel request failed (job_id=%s)", job_id)


def _raise_if_poll_deadline(job_id: int, deadline: float, last_error: str | None) -> None:
    """A healthy poll that runs out of budget is a timeout; errors until then are unknown."""
    if monotonic() < deadline:
        return
    if last_error is not None:
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            f"AAP workflow job {job_id} launched successfully but its completion "
            f"status is unknown — polling failed until the deadline. "
            f"Last error: {last_error}",
        )
    raise _failure(
        FailureCode.TIMEOUT,
        f"AAP workflow job {job_id} did not reach a terminal status before the timeout.",
    )


async def _fetch_workflow_job(aap: _AapClient, status_url: str, job_id: int) -> dict[str, Any]:
    """GET the workflow job. Transient statuses are raised as HTTP errors for the poll loop."""
    response = await aap.get(status_url)
    if response.status_code in TRANSIENT_POLL_STATUSES:
        raise httpx.HTTPStatusError(
            "transient poll status", request=response.request, response=response
        )
    if response.status_code in (401, 403):
        raise _map_status_error(response.status_code, "workflow job status poll")
    if response.status_code == 404:
        raise _failure(FailureCode.NOT_FOUND, f"AAP workflow job {job_id} disappeared.")
    if response.status_code >= 400:
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"Workflow job status poll failed: HTTP {response.status_code}.",
        )
    try:
        job_data = response.json()
    except ValueError as exc:
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"AAP returned invalid status data for workflow job {job_id}.",
        ) from exc
    if not isinstance(job_data, dict) or not isinstance(job_data.get("status"), str):
        raise _failure(
            FailureCode.REMOTE_REJECTED,
            f"AAP returned an invalid status response for workflow job {job_id}.",
        )
    return job_data


def _record_poll_error(
    job_id: int, consecutive_errors: int, exc: httpx.HTTPError
) -> tuple[int, str]:
    """Count one transient poll failure and stop once the consecutive-error cap is reached."""
    consecutive_errors += 1
    last_error = str(exc) or type(exc).__name__
    logger.warning(
        "Transient error polling workflow job status (job_id=%s, consecutive=%s)",
        job_id,
        consecutive_errors,
    )
    if consecutive_errors >= MAX_CONSECUTIVE_POLL_ERRORS:
        raise _failure(
            FailureCode.OUTCOME_UNKNOWN,
            f"AAP workflow job {job_id} launched successfully but its completion "
            f"status is unknown — polling failed {consecutive_errors} consecutive "
            f"times. Last error: {last_error}",
        ) from exc
    return consecutive_errors, last_error


async def _wait_for_next_poll(deadline: float, cancellation: Event | None) -> None:
    """Wait no longer than the poll interval, checking deadline and cancel often."""
    wait_until = min(POLL_INTERVAL_SECONDS, max(deadline - monotonic(), 0.0))
    end = monotonic() + wait_until
    while not _cancelled(cancellation):
        remaining = end - monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(0.25, remaining))


async def _poll_parent(
    aap: _AapClient, job_id: int, deadline: float, cancellation: Event | None
) -> dict[str, Any]:
    """Poll the parent workflow job until a terminal status.

    Timeout and lost contact are distinguished: poll errors that persist to the
    deadline (or past the consecutive-error cap) are ``OUTCOME_UNKNOWN``; a
    healthy poll loop that runs out of budget is ``TIMEOUT``. Neither path
    relaunches.
    """
    status_url = f"{AAP_API_PREFIX}/workflow_jobs/{job_id}/"
    consecutive_errors = 0
    last_error: str | None = None

    while True:
        if _cancelled(cancellation):
            await _cancel_workflow_job(aap, job_id)
            raise _failure(
                FailureCode.CANCELLED,
                "The AAP workflow observation was cancelled; an AAP cancel was requested.",
            )
        _raise_if_poll_deadline(job_id, deadline, last_error)
        try:
            job_data = await _fetch_workflow_job(aap, status_url, job_id)
        except httpx.HTTPError as exc:
            consecutive_errors, last_error = _record_poll_error(job_id, consecutive_errors, exc)
            await _wait_for_next_poll(deadline, cancellation)
            continue

        consecutive_errors = 0
        last_error = None
        status = job_data.get("status")
        if isinstance(status, str) and status.lower() in TERMINAL_STATUSES:
            logger.info("AAP workflow job reached terminal status (job_id=%s)", job_id)
            return job_data
        await _wait_for_next_poll(deadline, cancellation)


def _result_from_job_data(job_data: dict[str, Any], job_id: int, base_url: str) -> AapWfOutput:
    status = str(job_data.get("status", "")).lower()
    job_url = build_workflow_job_url(base_url, job_id)
    artifacts = job_data.get("artifacts")
    if not isinstance(artifacts, dict):
        artifacts = {}
    if status in FAILURE_STATUSES:
        # Completed observation of a failed parent: the failed branch of the
        # result union (recorded decision for AAP-98908).
        return AapWfOutput(
            status="failed",
            workflow_job_id=job_id,
            workflow_job_url=job_url,
            workflow_job_status=status,
            artifacts=artifacts,
            created=job_data.get("created"),
            started=job_data.get("started"),
            finished=job_data.get("finished"),
            error=f"AAP workflow job {job_id} finished with status: {status}",
        )
    return AapWfOutput(
        status="completed",
        workflow_job_id=job_id,
        workflow_job_url=job_url,
        workflow_job_status=status,
        artifacts=artifacts,
        created=job_data.get("created") or "",
        started=job_data.get("started") or "",
        finished=job_data.get("finished") or "",
    )


async def _execute(
    inputs: AapWfInput,
    connection: AapResolvedAuth,
    cancellation: Event | None,
    partial_result_reporter: Callable[[Mapping[str, Any]], None] | None,
) -> AapWfOutput:
    verify = _http_verify(connection)
    # The budget covers resolution, launch, and observation from the start of
    # execution, so a slow pre-launch phase cannot extend it, and every request
    # is bounded by the remaining budget.
    deadline = monotonic() + (
        inputs.timeout if inputs.timeout is not None else DEFAULT_TIMEOUT_SECONDS
    )
    async with httpx.AsyncClient(verify=verify, timeout=HTTP_TIMEOUT, trust_env=False) as client:
        aap = _AapClient(client, connection, deadline)
        job_id, _template_id = await _launch(aap, inputs, cancellation, deadline)
        if partial_result_reporter is not None:
            partial_result_reporter(
                {
                    "status": "running",
                    "workflow_job_id": job_id,
                    "workflow_job_url": build_workflow_job_url(connection.base_url, job_id),
                }
            )
        if monotonic() >= deadline:
            # The launch completed but consumed the whole budget: report the
            # known job id as an uncertain outcome rather than silently
            # leaving a running workflow unobserved (plan Step 5 policy).
            raise _failure(
                FailureCode.OUTCOME_UNKNOWN,
                f"AAP workflow job {job_id} launched successfully but the "
                "execution budget expired before observation could start; the "
                "workflow may still be running.",
            )
        job_data = await _poll_parent(aap, job_id, deadline, cancellation)
        return bound_result_size(_result_from_job_data(job_data, job_id, connection.base_url))


def execute_aap_wf(
    inputs: AapWfInput,
    connection: AapResolvedAuth,
    cancellation: Event | None = None,
    *,
    partial_result_reporter: Callable[[Mapping[str, Any]], None] | None = None,
) -> AapWfOutput:
    """Run the async AAP workflow operation from the synchronous SDK hook."""
    if cancellation is not None and cancellation.is_set():
        raise _failure(
            FailureCode.CANCELLED,
            "The AAP workflow step was cancelled before starting.",
            outcome="not_started",
        )
    return asyncio.run(_execute(inputs, connection, cancellation, partial_result_reporter))
