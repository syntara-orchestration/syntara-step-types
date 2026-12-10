"""Shared container bootstrap for the language-specific script images."""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml
from syntara_plugin.runtime import (
    ActionStep,
    InstalledStepManifest,
    StepBindings,
    StepDescriptor,
    step_registry_from_bindings,
)
from syntara_runtime_server import serve_container_runtime


def create_bindings_for(
    step_identity: str,
    step: ActionStep[Any, Any],
    manifest_path: Path | None = None,
) -> StepBindings:
    if manifest_path is None:
        manifest_path = Path("/app/manifest.yaml")
    with manifest_path.open() as manifest_file:
        manifest_doc = yaml.safe_load(manifest_file)

    installed_step = InstalledStepManifest.from_manifest(
        step_identity=step_identity,
        manifest=manifest_doc,
        assets={},
    )
    descriptor = StepDescriptor.for_installed_step(step, installed_step)
    bindings = StepBindings()
    bindings.bind(descriptor, step)
    return bindings


def serve(
    step_identity: str,
    bindings: StepBindings,
    *,
    additional_runtime_components: Sequence[Mapping[str, str]] = (),
) -> None:
    registry = step_registry_from_bindings(bindings)
    runtime_component_declarations = (
        {"name": "python", "executable": sys.executable},
        *additional_runtime_components,
    )
    serve_container_runtime(
        step_identity,
        registry,
        runtime_component_declarations=runtime_component_declarations,
    )
