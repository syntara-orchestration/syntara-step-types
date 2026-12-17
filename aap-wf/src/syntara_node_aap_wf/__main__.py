"""Container entrypoint for the mTLS-protected AAP Workflow runtime."""

from __future__ import annotations

from pathlib import Path

import yaml
from syntara_aap_common import credential_target_docs
from syntara_plugin.runtime import (
    InstalledStepManifest,
    StepBindings,
    StepDescriptor,
    step_registry_from_bindings,
)
from syntara_runtime_server import serve_container_runtime

from syntara_node_aap_wf import AapWfStep

STEP_IDENTITY = "syntara.aap.aap-wf"
_RUNTIME_COMPONENTS = ({"name": "python", "executable": "/app/.venv/bin/python3.12"},)


def create_bindings(manifest_path: Path | None = None) -> StepBindings:
    """Build the exact installed bindings used by the container entrypoint."""
    if manifest_path is None:
        manifest_path = Path(__file__).parent / "manifest.yaml"
        if not manifest_path.exists():
            manifest_path = Path(__file__).parents[2] / "manifest.yaml"
    with manifest_path.open() as f:
        manifest_doc = yaml.safe_load(f)

    installed_step = InstalledStepManifest.from_manifest(
        step_identity=STEP_IDENTITY,
        manifest=manifest_doc,
        assets={},  # No external assets for inline schemas
        credential_targets=credential_target_docs(
            Path(__file__).parent, ("integration.yaml", "aap-credential.yaml")
        ),
    )

    bindings = StepBindings()
    step = AapWfStep()
    descriptor = StepDescriptor.for_installed_step(step, installed_step)
    bindings.bind(descriptor, step)

    return bindings


def main() -> None:
    registry = step_registry_from_bindings(create_bindings())
    serve_container_runtime(
        STEP_IDENTITY,
        registry,
        runtime_component_declarations=_RUNTIME_COMPONENTS,
    )


if __name__ == "__main__":
    main()
