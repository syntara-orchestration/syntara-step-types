"""Pydantic models for the AAP Workflow step.

The input surface preserves the in-process adapter's author-facing schema
(``aap_workflow_job_template.schema.json``) minus the AO-only identifiers
(``integration_id`` / ``credential_id``), which AO resolves into the integration
endpoint and the declared credential before the container is invoked.

The output preserves the adapter's discriminated result union on ``status``
(Completed/Failed) in a single model: branch-specific required fields are
enforced by a model validator so the serialized result matches the adapter's
``oneOf`` schema exactly.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

# Mirrors the AO executor-parameter rules (AAP-104204): a padded variable name
# would bind the secret to a variable the playbook never reads, and binding
# values must be literal canonical credential UUIDs — never template
# expressions — so save-time credential:use checks see every credential a run
# can resolve. Credential IDs are never echoed back in error messages because
# a mistyped value may be a secret pasted into the wrong field.
EXTRA_VAR_CREDENTIAL_NAME_PATTERN = r"^\S(.*\S)?$"
CANONICAL_UUID_PATTERN = (
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_EXTRA_VAR_CREDENTIAL_NAME = re.compile(EXTRA_VAR_CREDENTIAL_NAME_PATTERN)
_CANONICAL_UUID = re.compile(CANONICAL_UUID_PATTERN)

# Reserved extra_vars key carrying the launch correlation token (see
# executor._launch); a credential binding must never target it.
LAUNCH_TOKEN_EXTRA_VAR = "_syntara_launch_token"


def validate_extra_var_credentials(value: dict[str, str]) -> dict[str, str]:
    """Shared validator for the extra_vars-to-credential binding map."""
    if not isinstance(value, dict):
        raise ValueError(
            "extra_var_credentials must be a map of variable name to credential UUID; "
            "template expressions are not allowed."
        )
    for name in value:
        if not isinstance(name, str) or not _EXTRA_VAR_CREDENTIAL_NAME.fullmatch(name):
            raise ValueError(
                "extra_var_credentials variable names must be non-empty and must not "
                "have surrounding whitespace."
            )
    for credential_id in value.values():
        if not isinstance(credential_id, str) or not _CANONICAL_UUID.fullmatch(credential_id):
            raise ValueError(
                "extra_var_credentials must be a map of variable name to credential UUID; "
                "template expressions are not allowed."
            )
    return value


class AapWfInput(BaseModel):
    """Launch inputs for an AAP workflow job template."""

    model_config = ConfigDict(extra="forbid")

    workflow_job_template_id: int | None = Field(default=None, ge=1)
    workflow_job_template_name: str | None = Field(default=None, min_length=1)
    organization_id: int | None = Field(default=None, ge=1)
    organization_name: str | None = Field(default=None, min_length=1)
    extra_vars: dict[str, Any] = Field(default_factory=dict)
    extra_var_credentials: dict[str, str] = Field(default_factory=dict)
    limit: str | None = None
    scm_branch: str | None = None
    tags: str | None = None
    skip_tags: str | None = None
    labels: list[str] = Field(default_factory=list)
    inventory_id: int | None = Field(default=None, ge=1)
    inventory_name: str | None = Field(default=None, min_length=1)
    timeout: int | None = Field(default=None, ge=1)

    @field_validator("extra_var_credentials")
    @classmethod
    def _validate_extra_var_credentials(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_extra_var_credentials(value)

    @model_validator(mode="after")
    def _validate_template_and_inventory(self) -> AapWfInput:
        # A variable may carry either a literal value or a credential binding,
        # never both: the bound secret would silently override the literal (or
        # vice versa) at launch time.
        overlapping = sorted(set(self.extra_var_credentials) & set(self.extra_vars))
        if overlapping:
            raise ValueError(
                "extra_vars must not define values for variables bound to credentials: "
                f"{', '.join(overlapping)}. Remove the literal from extra_vars and store "
                "the value on the credential."
            )
        if LAUNCH_TOKEN_EXTRA_VAR in self.extra_var_credentials:
            raise ValueError(
                f"extra_var_credentials must not bind the reserved key "
                f"'{LAUNCH_TOKEN_EXTRA_VAR}'."
            )
        has_organization = self.organization_id is not None or self.organization_name is not None
        if self.workflow_job_template_id is None:
            if self.workflow_job_template_name is None:
                raise ValueError(
                    "workflow_job_template_id or workflow_job_template_name is required."
                )
            if not has_organization:
                raise ValueError(
                    "workflow_job_template_name requires organization_id or "
                    "organization_name (or use workflow_job_template_id)."
                )
        if self.inventory_name is not None and not has_organization:
            # Name-based inventory override requires an organization selector,
            # matching the adapter schema's conditional.
            raise ValueError("inventory_name requires organization_id or organization_name.")
        return self


class AapWfOutput(BaseModel):
    """Observed result of a launched AAP workflow job.

    Preserves the adapter's discriminated result union on ``status``:

    - ``completed`` requires ``workflow_job_id``, ``created``, ``started``,
      and ``finished`` (the adapter's Completed Result branch).
    - ``failed`` requires ``error`` and ``workflow_job_id``; every other field
      may be null (the adapter's Failed Result branch).
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["completed", "failed"]
    workflow_job_id: int | None = None
    workflow_job_url: str | None = None
    workflow_job_status: str | None = None
    artifacts: dict[str, Any] = Field(default_factory=dict)
    created: str | None = None
    started: str | None = None
    finished: str | None = None
    error: str | None = None

    @model_serializer(mode="wrap")
    def _drop_none(self, handler: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        """Omit null fields, matching the adapter's serialized result shape.

        The manifest output is the adapter's discriminated union with
        ``additionalProperties: false`` per branch; pydantic's default dump
        would emit ``"error": null`` on the completed branch (and similar
        nulls on the failed branch), which the union rejects.
        """
        return {key: value for key, value in handler(self).items() if value is not None}

    @model_validator(mode="after")
    def _validate_union_branch(self) -> AapWfOutput:
        if self.status == "completed":
            missing = [
                name
                for name in ("workflow_job_id", "created", "started", "finished")
                if getattr(self, name) is None
            ]
            if missing:
                raise ValueError(
                    f"completed result requires non-null values for: {', '.join(missing)}."
                )
        elif self.error is None or self.workflow_job_status is None:
            raise ValueError("failed result requires error and workflow_job_status.")
        return self
