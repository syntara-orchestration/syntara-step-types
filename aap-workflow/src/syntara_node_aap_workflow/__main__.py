"""Bindings factory and dev-only insecure launcher for the AAP Workflow step.

Production containers never run this module's ``main``. The image entrypoint
is the SDK runtime server (``python -m syntara_plugin.runtime.server``),
which requires mutual TLS through the SDK's environment contract
(``SYNTARA_RUNTIME_GRPC_TLS_CERT`` / ``_KEY`` / ``_TLS_CLIENT_CA``) and loads
this package's bindings through the baked runtime config via
``create_bindings`` (module:factory syntax, see ``runtime-config.json``).

``main()`` remains only as a local dev/test launcher and refuses to start
unless ``--insecure`` is passed explicitly, so an accidental production use
fails closed.
"""

from __future__ import annotations

import argparse
import logging
import signal
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FrameType

import grpc
import yaml
from syntara_plugin.runtime import (
    InstalledStepManifest,
    StepBindings,
    StepDescriptor,
    add_container_runtime_service,
    step_registry_from_bindings,
)

from syntara_node_aap_workflow import AapWorkflowStep

STEP_IDENTITY = "syntara.aap.aap-workflow"
GRPC_ADDRESS = "0.0.0.0:50051"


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
        credential_targets=[
            yaml.safe_load((Path(__file__).parent / target).read_text())
            for target in ("integration.yaml", "aap-credential.yaml")
        ],
    )

    bindings = StepBindings()
    step = AapWorkflowStep()
    descriptor = StepDescriptor.for_installed_step(step, installed_step)
    bindings.bind(descriptor, step)

    return bindings


def main(argv: list[str] | None = None) -> None:
    """Start a dev/test-only insecure gRPC server; never use as a workload."""
    parser = argparse.ArgumentParser(
        description="Dev-only insecure launcher for the AAP Workflow step server."
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Acknowledge that this insecure listener is for local tests only.",
    )
    parser.add_argument("--address", default=GRPC_ADDRESS)
    args = parser.parse_args(argv)
    if not args.insecure:
        parser.error(
            "refusing to start an insecure gRPC listener; production containers "
            "must run 'python -m syntara_plugin.runtime.server' with the SDK's "
            "TLS environment contract (SYNTARA_RUNTIME_GRPC_TLS_CERT/_KEY/"
            "_TLS_CLIENT_CA). Pass --insecure only for local tests."
        )

    logging.basicConfig(level=logging.INFO)
    registry = step_registry_from_bindings(create_bindings())

    # Reserve enough threads so Cancel and Health RPCs can always get a thread,
    # even when the maximum number of concurrent Execute calls are in flight.
    server = grpc.server(ThreadPoolExecutor(max_workers=10))
    add_container_runtime_service(server, registry)
    server.add_insecure_port(args.address)
    server.start()
    logging.warning(
        "AAP Workflow step DEV server started WITHOUT TLS on %s (identity=%s) "
        "— local testing only, never a production workload.",
        args.address,
        STEP_IDENTITY,
    )

    def _shutdown(sig: int, frame: FrameType | None) -> None:
        server.stop(5)

    signal.signal(signal.SIGTERM, _shutdown)
    server.wait_for_termination()


if __name__ == "__main__":
    main()
