"""Start the SDK ContainerService for the AAP job-template step."""

from __future__ import annotations

from syntara_plugin.runtime import step_registry_from_bindings
from syntara_runtime_server import serve_container_runtime

from .runtime import create_bindings

STEP_IDENTITY = "syntara.aap-job.aap-job"
_RUNTIME_COMPONENTS = ({"name": "python", "executable": "/app/.venv/bin/python3.12"},)


def main() -> None:
    """Serve the installed AAP binding over the EP-authenticated gRPC channel."""
    registry = step_registry_from_bindings(create_bindings())
    serve_container_runtime(
        STEP_IDENTITY,
        registry,
        runtime_component_declarations=_RUNTIME_COMPONENTS,
    )


if __name__ == "__main__":
    main()
