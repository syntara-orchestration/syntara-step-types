"""Executor tests for the AAP Workflow step (plan Step 4).

Uses respx to fake the AAP gateway API and covers the failure semantics
recorded in the plan: pre-send vs post-send loss, launch rejection mapping,
parent-only polling, transient poll retries, timeout vs lost contact, and
cancellation with a best-effort AAP cancel.
"""

from __future__ import annotations

import json
from threading import Event

import httpx
import pytest
import respx
from syntara_node_aap_wf import executor
from syntara_node_aap_wf._auth import AapResolvedAuth
from syntara_node_aap_wf._models import AapWfInput
from syntara_node_aap_wf.executor import execute_aap_wf
from syntara_plugin.runtime import ContainerInvocationError, FailureCode

BASE = "https://aap.example.com"
PREFIX = f"{BASE}{executor.AAP_API_PREFIX}"

CONNECTION = AapResolvedAuth(
    base_url=BASE,
    auth_headers={"Authorization": "Bearer tok"},
    basic_auth=None,
    verify_ssl=True,
    ca_certificate=None,
)


def _fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor, "POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(executor, "RESOLUTION_BACKOFF_SECONDS", 0.01)


def _job(status: str, **extra: object) -> dict:
    return {
        "id": 7,
        "status": status,
        "artifacts": {"result": "done"},
        "created": "2026-01-01T00:00:00Z",
        "started": "2026-01-01T00:00:01Z",
        "finished": "2026-01-01T00:00:02Z",
        **extra,
    }


def _launch_route(**kwargs: object) -> object:
    return respx.post(f"{PREFIX}/workflow_job_templates/42/launch/").mock(**kwargs)


def _status_route(**kwargs: object) -> object:
    return respx.get(f"{PREFIX}/workflow_jobs/7/").mock(**kwargs)


@respx.mock
def test_successful_launch_and_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)

    assert output.status == "completed"
    assert output.workflow_job_id == 7
    assert output.workflow_job_status == "successful"
    assert output.workflow_job_url == f"{BASE}/execution/jobs/workflow/7/output"
    assert output.artifacts == {"result": "done"}
    assert output.created == "2026-01-01T00:00:00Z"


@respx.mock
def test_partial_result_is_reported_after_launch_before_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    events: list[tuple[str, object]] = []

    def _launch(request: httpx.Request) -> httpx.Response:
        events.append(("launch", None))
        return httpx.Response(201, json={"id": 7})

    def _poll(request: httpx.Request) -> httpx.Response:
        events.append(("poll", None))
        return httpx.Response(200, json=_job("successful"))

    _launch_route(side_effect=_launch)
    _status_route(side_effect=_poll)

    output = execute_aap_wf(
        AapWfInput(workflow_job_template_id=42),
        CONNECTION,
        partial_result_reporter=lambda data: events.append(("partial", dict(data))),
    )

    assert output.status == "completed"
    assert events == [
        ("launch", None),
        (
            "partial",
            {
                "status": "running",
                "workflow_job_id": 7,
                "workflow_job_url": f"{BASE}/execution/jobs/workflow/7/output",
            },
        ),
        ("poll", None),
    ]


@respx.mock
def test_launch_body_maps_fields_like_the_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    route = _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    execute_aap_wf(
        AapWfInput(
            workflow_job_template_id=42,
            extra_vars={"env": "prod"},
            limit="host1",
            scm_branch="devel",
            tags="install",
            skip_tags="debug",
            inventory_id=5,
        ),
        CONNECTION,
    )

    import json

    body = json.loads(route.calls[0].request.read())
    # The correlation token is attached under a reserved key (plan Step 5).
    token = body["extra_vars"].pop(executor.LAUNCH_TOKEN_EXTRA_VAR)
    assert len(token) == 32
    assert body == {
        "inventory": 5,
        "extra_vars": {"env": "prod"},
        "limit": "host1",
        "scm_branch": "devel",
        "job_tags": "install",  # tags → job_tags, matching the adapter
        "skip_tags": "debug",
    }


@respx.mock
def test_template_name_lookup_resolves_then_launches(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    respx.get(f"{PREFIX}/workflow_job_templates/").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 42}]})
    )
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(
        AapWfInput(workflow_job_template_name="example-workflow", organization_name="Default"),
        CONNECTION,
    )
    assert output.status == "completed"


@respx.mock
def test_missing_template_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    respx.get(f"{PREFIX}/workflow_job_templates/").mock(
        return_value=httpx.Response(200, json={"results": []})
    )
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(
            AapWfInput(workflow_job_template_name="nope", organization_name="Default"),
            CONNECTION,
        )
    assert exc_info.value.code == FailureCode.NOT_FOUND
    assert exc_info.value.retryable is False


@pytest.mark.parametrize(
    ("status_code", "expected_code"),
    [
        (401, FailureCode.AUTHENTICATION_FAILED),
        (403, FailureCode.AUTHORIZATION_FAILED),
        (404, FailureCode.NOT_FOUND),
        # 500/502/503/504 are ambiguous (reconciled separately); 429 is a
        # throttle before acceptance — the launch did not happen.
        (429, FailureCode.REMOTE_REJECTED),
    ],
)
@respx.mock
def test_launch_rejection_mapping(
    monkeypatch: pytest.MonkeyPatch, status_code: int, expected_code: FailureCode
) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(status_code, json={}))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == expected_code
    assert exc_info.value.retryable is False


@respx.mock
def test_connection_loss_before_send_is_retryable_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    _launch_route(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.UPSTREAM_TRANSIENT
    assert exc_info.value.retryable is True


def _jobs_route(**kwargs: object) -> object:
    return respx.get(f"{PREFIX}/workflow_job_templates/42/jobs/").mock(**kwargs)


def _correlated_job(token_value: str, status: str = "running") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "results": [
                {"id": 7, "status": status, "extra_vars": {"_syntara_launch_token": token_value}}
            ]
        },
    )


@respx.mock
def test_lost_launch_response_is_outcome_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A POST that may have been sent is never blindly retried — uncertain launch."""
    _fast_polls(monkeypatch)
    launch = _launch_route(side_effect=httpx.ReadTimeout("lost"))
    _jobs_route(return_value=httpx.Response(200, json={"results": []}))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.OUTCOME_UNKNOWN
    assert exc_info.value.retryable is False
    # An empty lookup is not proof the launch did not happen — exactly one POST.
    assert launch.call_count == 1


@respx.mock
def test_launch_body_carries_correlation_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    route = _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))
    execute_aap_wf(AapWfInput(workflow_job_template_id=42, extra_vars={"env": "prod"}), CONNECTION)
    import json

    extra_vars = json.loads(route.calls[0].request.read())["extra_vars"]
    assert extra_vars["env"] == "prod"  # user extra_vars preserved
    assert executor.LAUNCH_TOKEN_EXTRA_VAR in extra_vars  # token attached
    assert len(extra_vars[executor.LAUNCH_TOKEN_EXTRA_VAR]) == 32  # uuid4 hex


@respx.mock
def test_reserved_extra_var_key_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(
            AapWfInput(
                workflow_job_template_id=42,
                extra_vars={executor.LAUNCH_TOKEN_EXTRA_VAR: "spoof"},
            ),
            CONNECTION,
        )
    assert exc_info.value.code == FailureCode.INVALID_INPUT


@respx.mock
def test_lost_launch_adopts_correlated_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lost response reconciles via the token and never re-POSTs."""
    _fast_polls(monkeypatch)

    token_holder: dict[str, str] = {}

    def _launch_side_effect(request: httpx.Request) -> httpx.Response:
        import json

        token_holder["token"] = json.loads(request.read())["extra_vars"][
            executor.LAUNCH_TOKEN_EXTRA_VAR
        ]
        raise httpx.ReadTimeout("lost")

    launch = _launch_route(side_effect=_launch_side_effect)

    def _jobs_side_effect(request: httpx.Request) -> httpx.Response:
        return _correlated_job(token_holder.get("token", ""))

    _jobs_route(side_effect=_jobs_side_effect)
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)

    assert output.status == "completed"
    assert output.workflow_job_id == 7
    assert launch.call_count == 1  # adopted; no second POST


@respx.mock
def test_adoption_matches_pre_terminal_states(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    token_holder: dict[str, str] = {}

    def _capture(request: httpx.Request) -> httpx.Response:
        import json

        token_holder["token"] = json.loads(request.read())["extra_vars"][
            executor.LAUNCH_TOKEN_EXTRA_VAR
        ]
        raise httpx.ReadTimeout("lost")

    _launch_route(side_effect=_capture)

    def _pending_job(request: httpx.Request) -> httpx.Response:
        return _correlated_job(token_holder.get("token", ""), status="pending")

    _jobs_route(side_effect=_pending_job)
    _status_route(return_value=httpx.Response(200, json=_job("successful")))
    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert output.status == "completed"


@respx.mock
def test_adoption_adopts_terminal_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A token match that already finished is adopted — never re-launched."""
    _fast_polls(monkeypatch)
    token_holder: dict[str, str] = {}

    def _capture(request: httpx.Request) -> httpx.Response:
        import json

        token_holder["token"] = json.loads(request.read())["extra_vars"][
            executor.LAUNCH_TOKEN_EXTRA_VAR
        ]
        raise httpx.ReadTimeout("lost")

    launch = _launch_route(side_effect=_capture)

    # The correlated job already finished before the lost response was
    # reconciled; adopting it must yield its terminal result, not a relaunch.
    def _failed_job(request: httpx.Request) -> httpx.Response:
        return _correlated_job(token_holder.get("token", ""), status="failed")

    _jobs_route(side_effect=_failed_job)
    _status_route(return_value=httpx.Response(200, json=_job("failed")))

    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)

    assert output.status == "failed"
    assert output.workflow_job_id == 7
    assert output.workflow_job_status == "failed"
    assert launch.call_count == 1  # adopted; no second POST


@respx.mock
def test_adoption_of_finished_job_returns_terminal_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful correlated job adopted after the fact completes the step."""
    _fast_polls(monkeypatch)
    token_holder: dict[str, str] = {}

    def _capture(request: httpx.Request) -> httpx.Response:
        import json

        token_holder["token"] = json.loads(request.read())["extra_vars"][
            executor.LAUNCH_TOKEN_EXTRA_VAR
        ]
        raise httpx.ReadTimeout("lost")

    launch = _launch_route(side_effect=_capture)

    def _finished_job(request: httpx.Request) -> httpx.Response:
        return _correlated_job(token_holder.get("token", ""), status="successful")

    _jobs_route(side_effect=_finished_job)
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)

    assert output.status == "completed"
    assert launch.call_count == 1


@respx.mock
def test_empty_reconciliation_never_relaunches(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty token lookup must not trigger a second launch POST.

    The first POST may still be processing or the job may not be visible to
    the list endpoint yet; a second POST could duplicate the workflow.
    """
    _fast_polls(monkeypatch)
    launch = _launch_route(side_effect=httpx.ReadTimeout("lost"))
    _jobs_route(return_value=httpx.Response(200, json={"results": []}))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.OUTCOME_UNKNOWN
    assert launch.call_count == 1  # never re-POSTed


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
@respx.mock
def test_ambiguous_5xx_launch_with_no_job_is_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    """A 5xx does not prove rejection — reconcile, never report REMOTE_REJECTED."""
    _fast_polls(monkeypatch)
    launch = _launch_route(return_value=httpx.Response(status_code, json={}))
    _jobs_route(return_value=httpx.Response(200, json={"results": []}))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.OUTCOME_UNKNOWN
    assert launch.call_count == 1


@respx.mock
def test_ambiguous_5xx_launch_adopts_correlated_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 whose job was actually created is adopted through the token."""
    _fast_polls(monkeypatch)
    token_holder: dict[str, str] = {}

    def _launch_side_effect(request: httpx.Request) -> httpx.Response:
        import json

        token_holder["token"] = json.loads(request.read())["extra_vars"][
            executor.LAUNCH_TOKEN_EXTRA_VAR
        ]
        return httpx.Response(503, json={})

    launch = _launch_route(side_effect=_launch_side_effect)

    def _jobs_side_effect(request: httpx.Request) -> httpx.Response:
        return _correlated_job(token_holder.get("token", ""))

    _jobs_route(side_effect=_jobs_side_effect)
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)

    assert output.status == "completed"
    assert output.workflow_job_id == 7
    assert launch.call_count == 1  # adopted; no second POST


@respx.mock
def test_launch_429_is_still_remote_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 is a throttle before acceptance — the launch did not happen."""
    _fast_polls(monkeypatch)
    launch = _launch_route(return_value=httpx.Response(429, json={}))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.REMOTE_REJECTED
    assert launch.call_count == 1


@respx.mock
def test_ambiguous_reconciliation_is_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    token_holder: dict[str, str] = {}

    def _capture(request: httpx.Request) -> httpx.Response:
        import json

        token_holder["token"] = json.loads(request.read())["extra_vars"][
            executor.LAUNCH_TOKEN_EXTRA_VAR
        ]
        raise httpx.ReadTimeout("lost")

    _launch_route(side_effect=_capture)

    def _two_matches(request: httpx.Request) -> httpx.Response:
        token = token_holder.get("token", "")
        return httpx.Response(
            200,
            json={
                "results": [
                    {"id": 7, "status": "running", "extra_vars": {"_syntara_launch_token": token}},
                    {"id": 8, "status": "running", "extra_vars": {"_syntara_launch_token": token}},
                ]
            },
        )

    _jobs_route(side_effect=_two_matches)
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.OUTCOME_UNKNOWN


@respx.mock
def test_failed_reconciliation_lookup_is_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    _launch_route(side_effect=httpx.ReadTimeout("lost"))
    _jobs_route(side_effect=httpx.ConnectError("lookup lost"))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.OUTCOME_UNKNOWN


@respx.mock
def test_parent_failure_status_returns_failed_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("failed")))

    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)

    assert output.status == "failed"
    assert output.workflow_job_id == 7
    assert output.workflow_job_status == "failed"
    assert output.error is not None
    assert "failed" in output.error


@respx.mock
def test_transparent_poll_errors_retry_then_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(
        side_effect=[
            httpx.Response(500),  # transient during polling
            httpx.Response(503),  # transient during polling
            httpx.Response(200, json=_job("successful")),
        ]
    )
    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert output.status == "completed"


@respx.mock
def test_consecutive_poll_errors_report_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(500))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.OUTCOME_UNKNOWN
    assert exc_info.value.retryable is False


@respx.mock
def test_healthy_polls_past_deadline_is_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("running", finished=None)))
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42, timeout=1), CONNECTION)
    assert exc_info.value.code == FailureCode.TIMEOUT


@respx.mock
def test_cancellation_requests_aap_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("running", finished=None)))
    cancel_route = respx.post(f"{PREFIX}/workflow_jobs/7/cancel/").mock(
        return_value=httpx.Response(202, json={})
    )

    cancellation = Event()

    def _set_cancel_after_first_poll(request: httpx.Request) -> httpx.Response:
        cancellation.set()
        return httpx.Response(200, json=_job("running", finished=None))

    _status_route(side_effect=_set_cancel_after_first_poll)

    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION, cancellation)
    assert exc_info.value.code == FailureCode.CANCELLED
    assert cancel_route.called  # best-effort cancel was requested


@respx.mock
def test_failed_cancel_post_still_reports_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    cancellation = Event()

    def _set_cancel(request: httpx.Request) -> httpx.Response:
        cancellation.set()
        return httpx.Response(200, json=_job("running", finished=None))

    _status_route(side_effect=_set_cancel)
    respx.post(f"{PREFIX}/workflow_jobs/7/cancel/").mock(
        side_effect=httpx.ConnectError("cancel lost")
    )
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION, cancellation)
    assert exc_info.value.code == FailureCode.CANCELLED


def test_cancellation_before_start_skips_aap() -> None:
    cancellation = Event()
    cancellation.set()
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION, cancellation)
    assert exc_info.value.code == FailureCode.CANCELLED
    assert exc_info.value.safe_message  # user-safe message present


@respx.mock
def test_label_creation_and_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    # Template-ID-only input with labels: the organization is derived from
    # the template's detail instead of an unfiltered organization lookup.
    template_detail = respx.get(f"{PREFIX}/workflow_job_templates/42/").mock(
        return_value=httpx.Response(200, json={"id": 42, "organization": 1})
    )
    org_lookup = respx.get(f"{PREFIX}/organizations/").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 1}, {"id": 2}]})
    )
    respx.get(f"{PREFIX}/labels/").mock(return_value=httpx.Response(200, json={"results": []}))
    create_label = respx.post(f"{PREFIX}/labels/").mock(
        return_value=httpx.Response(201, json={"id": 99})
    )
    launch = _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42, labels=["deploy"]), CONNECTION)
    assert output.status == "completed"
    assert template_detail.called
    assert not org_lookup.called  # multi-org instance no longer fails here
    assert create_label.called
    import json

    label_params = dict(respx.get(f"{PREFIX}/labels/").calls[0].request.url.params)
    assert label_params["organization"] == "1"
    assert json.loads(launch.calls[0].request.read())["labels"] == [99]


@respx.mock
def test_labels_with_organization_name_still_use_org_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    respx.get(f"{PREFIX}/organizations/").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 1}]})
    )
    respx.get(f"{PREFIX}/labels/").mock(return_value=httpx.Response(200, json={"results": []}))
    respx.post(f"{PREFIX}/labels/").mock(return_value=httpx.Response(201, json={"id": 99}))
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(
        AapWfInput(workflow_job_template_id=42, organization_name="Default", labels=["deploy"]),
        CONNECTION,
    )
    assert output.status == "completed"


@respx.mock
def test_template_detail_transient_error_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_polls(monkeypatch)
    respx.get(f"{PREFIX}/workflow_job_templates/42/").mock(
        side_effect=[
            httpx.Response(503, json={}),
            httpx.Response(200, json={"id": 42, "organization": 1}),
        ]
    )
    respx.get(f"{PREFIX}/labels/").mock(return_value=httpx.Response(200, json={"results": []}))
    respx.post(f"{PREFIX}/labels/").mock(return_value=httpx.Response(201, json={"id": 99}))
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(AapWfInput(workflow_job_template_id=42, labels=["deploy"]), CONNECTION)
    assert output.status == "completed"


@respx.mock
def test_invalid_label_name_rejected_before_any_call() -> None:
    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42, labels=["bad;label"]), CONNECTION)
    assert exc_info.value.code == FailureCode.INVALID_INPUT


@respx.mock
def test_cancellation_during_resolution_skips_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancellation arriving during pre-launch resolution must not launch."""
    _fast_polls(monkeypatch)
    cancellation = Event()
    launch = _launch_route(return_value=httpx.Response(201, json={"id": 7}))

    def _cancel_during_lookup(request: httpx.Request) -> httpx.Response:
        cancellation.set()
        return httpx.Response(200, json={"results": [{"id": 42}]})

    respx.get(f"{PREFIX}/workflow_job_templates/").mock(side_effect=_cancel_during_lookup)

    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(
            AapWfInput(workflow_job_template_name="example-workflow", organization_id=3),
            CONNECTION,
            cancellation,
        )
    assert exc_info.value.code == FailureCode.CANCELLED
    assert not launch.called  # no launch POST was sent


@respx.mock
def test_timeout_expiring_during_resolution_skips_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A budget consumed by pre-launch resolution must not start a workflow."""
    _fast_polls(monkeypatch)
    # Fake clock: the deadline starts at t=0 with timeout=1; each resolution
    # lookup advances the clock past the budget before the launch POST.
    clock = iter([0.0, 10.0, 10.0])
    monkeypatch.setattr(executor, "monotonic", lambda: next(clock))
    launch = _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    respx.get(f"{PREFIX}/workflow_job_templates/").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 42}]})
    )

    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(
            AapWfInput(workflow_job_template_name="example-workflow", organization_id=3, timeout=1),
            CONNECTION,
        )
    assert exc_info.value.code == FailureCode.TIMEOUT
    assert not launch.called  # no launch POST was sent


@respx.mock
def test_template_lookup_with_organization_id_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """organization_id selects the organization without requiring a name."""
    _fast_polls(monkeypatch)
    lookup = respx.get(f"{PREFIX}/workflow_job_templates/").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 42}]})
    )
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(
        AapWfInput(workflow_job_template_name="example-workflow", organization_id=3),
        CONNECTION,
    )
    assert output.status == "completed"
    params = dict(lookup.calls[0].request.url.params)
    assert params["organization"] == "3"
    assert "organization__name" not in params


@respx.mock
def test_template_lookup_with_organization_name_uses_name_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_polls(monkeypatch)
    lookup = respx.get(f"{PREFIX}/workflow_job_templates/").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 42}]})
    )
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    execute_aap_wf(
        AapWfInput(workflow_job_template_name="example-workflow", organization_name="Default"),
        CONNECTION,
    )
    params = dict(lookup.calls[0].request.url.params)
    assert params["organization__name"] == "Default"
    assert "organization" not in params


@respx.mock
def test_organization_id_skips_label_organization_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Labels with organization_id must not query organizations by name."""
    _fast_polls(monkeypatch)
    org_lookup = respx.get(f"{PREFIX}/organizations/").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 1}]})
    )
    respx.get(f"{PREFIX}/labels/").mock(return_value=httpx.Response(200, json={"results": []}))
    respx.post(f"{PREFIX}/labels/").mock(return_value=httpx.Response(201, json={"id": 99}))
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(
        AapWfInput(workflow_job_template_id=42, organization_id=3, labels=["deploy"]),
        CONNECTION,
    )
    assert output.status == "completed"
    assert not org_lookup.called  # the ID was used directly


@respx.mock
def test_organization_lookup_transient_error_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429/5xx during organization lookup retries instead of NOT_FOUND."""
    _fast_polls(monkeypatch)
    respx.get(f"{PREFIX}/organizations/").mock(
        side_effect=[
            httpx.Response(429, json={}),  # transient, no results body
            httpx.Response(200, json={"results": [{"id": 1}]}),
        ]
    )
    respx.get(f"{PREFIX}/labels/").mock(return_value=httpx.Response(200, json={"results": []}))
    respx.post(f"{PREFIX}/labels/").mock(return_value=httpx.Response(201, json={"id": 99}))
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))
    _status_route(return_value=httpx.Response(200, json=_job("successful")))

    output = execute_aap_wf(
        AapWfInput(workflow_job_template_id=42, organization_name="Default", labels=["deploy"]),
        CONNECTION,
    )
    assert output.status == "completed"  # retried and succeeded, not NOT_FOUND


def test_input_accepts_template_name_with_organization_id() -> None:
    """Name-based lookup no longer requires organization_name when an ID is given."""
    inputs = AapWfInput(workflow_job_template_name="example-workflow", organization_id=3)
    assert inputs.organization_id == 3


def test_input_name_without_any_organization_is_rejected() -> None:
    with pytest.raises(ValueError, match="organization_id or"):
        AapWfInput(workflow_job_template_name="example-workflow")


@respx.mock
def test_launch_completing_after_deadline_reports_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 201 that arrives after the budget expired must not silently unobserve.

    The job is known, so the failure names it — AO's reconciliation path can
    act on the id — instead of a bare TIMEOUT leaving a running workflow.
    """
    _fast_polls(monkeypatch)
    # Fake clock: deadline starts at t=0 with timeout=1; the launch POST
    # completes after the budget has expired.
    clock = iter([0.0, 0.5, 10.0, 10.0, 10.0])
    monkeypatch.setattr(executor, "monotonic", lambda: next(clock))
    _launch_route(return_value=httpx.Response(201, json={"id": 7}))

    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42, timeout=1), CONNECTION)
    assert exc_info.value.code == FailureCode.OUTCOME_UNKNOWN
    assert "7" in str(exc_info.value.safe_message)


def test_budget_timeout_bounds_remaining_read_timeout() -> None:
    """A small remaining budget must shrink the per-request read timeout."""
    deadline = executor.monotonic() + 2.0
    timeout = executor._budget_timeout(deadline)
    assert timeout.read is not None
    assert timeout.read <= 2.0
    # With plenty of budget, the client's 30-second default applies.
    deadline = executor.monotonic() + 600.0
    timeout = executor._budget_timeout(deadline)
    assert timeout.read == executor.HTTP_TIMEOUT.read


@respx.mock
def test_launch_400_retries_once_without_the_correlation_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A survey-validating template rejects the token; a 400 creates no job."""
    _fast_polls(monkeypatch)
    bodies: list[dict] = []

    def _launch_side_effect(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.read()))
        if len(bodies) == 1:
            return httpx.Response(400, json={"extra_vars": ["not allowed"]})
        return httpx.Response(201, json={"id": 7})

    launch = _launch_route(side_effect=_launch_side_effect)
    _status_route(return_value=httpx.Response(200, json=_job("successful")))
    execute_aap_wf(AapWfInput(workflow_job_template_id=42, extra_vars={"v1": "a"}), CONNECTION)

    assert executor.LAUNCH_TOKEN_EXTRA_VAR in bodies[0]["extra_vars"]
    assert executor.LAUNCH_TOKEN_EXTRA_VAR not in bodies[1]["extra_vars"]
    assert bodies[1]["extra_vars"] == {"v1": "a"}
    assert len(launch.calls) == 2
    assert json.loads(launch.calls[1].request.read())["extra_vars"] == {"v1": "a"}


@respx.mock
def test_launch_400_without_token_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 400 that persists without the token maps to a rejected launch."""
    _fast_polls(monkeypatch)
    _launch_route(return_value=httpx.Response(400, json={"variables_needed_to_start": []}))

    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.REMOTE_REJECTED


@respx.mock
def test_lost_launch_after_token_removal_reports_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Token stripped by a 400 retry, then a lost POST reports unknown."""
    _fast_polls(monkeypatch)
    attempts: list[str] = []

    def _launch_side_effect(request: httpx.Request) -> httpx.Response:
        attempts.append(request.read().decode())
        if len(attempts) == 1:
            return httpx.Response(400, json={"extra_vars": ["not allowed"]})
        raise httpx.ReadTimeout("lost")

    _launch_route(side_effect=_launch_side_effect)

    with pytest.raises(ContainerInvocationError) as exc_info:
        execute_aap_wf(AapWfInput(workflow_job_template_id=42), CONNECTION)
    assert exc_info.value.code == FailureCode.OUTCOME_UNKNOWN
