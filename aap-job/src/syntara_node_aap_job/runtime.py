"""Runtime bindings factory for the AAP job-template workload image."""

from __future__ import annotations

from pathlib import Path

import yaml
from syntara_aap_common import credential_target_docs
from syntara_plugin.runtime import InstalledStepManifest, StepBindings, StepDescriptor

from . import AAPJobTemplateStep


def create_bindings(manifest_path: Path | None = None) -> StepBindings:
    """Load the installed action and bind its implementation."""
    if manifest_path is None:
        manifest_path = Path(__file__).parent / "manifest.yaml"
        if not manifest_path.exists():
            manifest_path = Path(__file__).parents[2] / "manifest.yaml"
    with manifest_path.open() as file:
        manifest_doc = yaml.safe_load(file)
    credential_targets = credential_target_docs(
        Path(__file__).parent, ("integration.yaml", "aap-credential.yaml")
    )
    installed_step = InstalledStepManifest.from_manifest(
        step_identity="syntara.aap-job.aap-job",
        manifest=manifest_doc,
        assets={},
        credential_targets=credential_targets,
    )
    step = AAPJobTemplateStep()
    descriptor = StepDescriptor.for_installed_step(step, installed_step)
    bindings = StepBindings()
    bindings.bind(descriptor, step)
    return bindings
