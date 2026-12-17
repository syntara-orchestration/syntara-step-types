"""Typed inputs and outputs for the AAP job template step."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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


class AAPJobTemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    job_template_id: int | None = Field(default=None, ge=1)
    job_template_name: str | None = None
    organization_id: int | None = Field(default=None, ge=1, alias="organizationId")
    organization_name: str | None = None
    inventory_id: int | None = Field(default=None, ge=1)
    inventory_name: str | None = None
    extra_vars: dict[str, Any] = Field(default_factory=dict)
    extra_var_credentials: dict[str, str] = Field(default_factory=dict)
    limit: str | None = None
    tags: str | None = None
    skip_tags: str | None = None
    labels: list[str] | None = Field(default=None, max_length=100)
    job_credentials: list[int] | None = None
    credential_names: list[str] | None = Field(default=None, alias="credentialNames")
    verbosity: int = Field(default=0, ge=0, le=5)
    job_type: Literal["run", "check"] | None = None
    forks: int | None = Field(default=None, ge=0)
    job_slicing: int | None = Field(default=None, ge=1)
    diff_mode: bool | None = None
    execution_environment: str | None = None
    instance_group_id: int | None = Field(default=None, ge=1)
    instance_group_name: str | None = None
    timeout_seconds: int = Field(default=3600, ge=1, le=86400)

    @field_validator("extra_var_credentials")
    @classmethod
    def _validate_extra_var_credentials(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_extra_var_credentials(value)

    @model_validator(mode="after")
    def validate_resource_references(self) -> AAPJobTemplateInput:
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
        if self.job_template_id is None and not self.job_template_name:
            raise ValueError("Either job_template_id or job_template_name must be provided")
        if self.job_template_id is None and self.job_template_name and not self.organization_name:
            raise ValueError("organization_name is required when using job_template_name")
        if self.inventory_id is None and self.inventory_name and not self.organization_name:
            raise ValueError("organization_name is required when using inventory_name")
        if (
            self.instance_group_id is None
            and self.instance_group_name
            and not self.organization_name
        ):
            raise ValueError("organization_name is required when using instance_group_name")
        if self.labels and self.organization_id is None and not self.organization_name:
            raise ValueError("organization_id or organization_name is required when using labels")
        return self


class AAPJobTemplateOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: int
    job_url: str
    job_status: str
    artifacts: dict[str, Any]
    created: str
    started: str
    finished: str
