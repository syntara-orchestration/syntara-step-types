"""Serve the AO task agent Action over the SDK container protocol."""

from __future__ import annotations

from pathlib import Path

import yaml
from syntara_plugin.runtime import (
    InstalledStepManifest,
    StepBindings,
    StepDescriptor,
    step_registry_from_bindings,
)
from syntara_runtime_server import serve_container_runtime

from syntara_node_ao_task_agent import AOTaskAgentStep

STEP_IDENTITY = "syntara.ao-task-agent.ao-task-agent"
_RUNTIME_COMPONENTS = ({"name": "python", "executable": "/app/.venv/bin/python3.12"},)


def create_bindings(manifest_path: Path | None = None) -> StepBindings:
    """Build the installed binding served by this immutable image."""
    if manifest_path is None:
        installed_manifest = Path(__file__).with_name("manifest.yaml")
        manifest_path = (
            installed_manifest
            if installed_manifest.is_file()
            else Path(__file__).parents[2] / "manifest.yaml"
        )
    path = manifest_path
    with path.open(encoding="utf-8") as stream:
        manifest = yaml.safe_load(stream)
    installed = InstalledStepManifest.from_manifest(
        step_identity=STEP_IDENTITY,
        manifest=manifest,
        assets={},
        credential_targets=[],
    )
    step = AOTaskAgentStep()
    bindings = StepBindings()
    bindings.bind(StepDescriptor.for_installed_step(step, installed), step)
    return bindings


def main() -> None:
    """Serve the SDK ContainerRuntimeService through the shared mTLS listener."""
    registry = step_registry_from_bindings(create_bindings())
    serve_container_runtime(
        STEP_IDENTITY,
        registry,
        runtime_component_declarations=_RUNTIME_COMPONENTS,
    )


if __name__ == "__main__":
    main()
