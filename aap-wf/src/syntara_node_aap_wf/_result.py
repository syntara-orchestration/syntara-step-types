"""Result projection helpers for the AAP Workflow step.

- ``workflow_job_url`` provenance (plan Step 3): the in-process adapter derives
  it from the integration base URL and the job id via ``build_aap_job_url``
  (``{base_url}/execution/jobs/workflow/{job_id}/output``); it is not taken
  from the AAP response. The container derives it the same way.
- Result size policy: the SDK permits 1 MiB for the entire serialized result.
  Oversized results fail without altering ``artifacts`` or identity fields.
"""

from __future__ import annotations

from syntara_aap_common import MAX_RESULT_BYTES, ensure_result_size

from ._models import AapWfOutput


def build_workflow_job_url(base_url: str, job_id: int) -> str:
    """Build the AAP UI URL for a workflow job, matching the adapter."""
    return f"{base_url.rstrip('/')}/execution/jobs/workflow/{job_id}/output"


def bound_result_size(output: AapWfOutput) -> AapWfOutput:
    """Reject output that exceeds the SDK limit without changing its data."""
    return ensure_result_size(output, "Workflow result")
