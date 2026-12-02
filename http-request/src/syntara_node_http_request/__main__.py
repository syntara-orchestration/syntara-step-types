"""Container entrypoint: starts the gRPC ContainerService for the HTTP request step."""

from __future__ import annotations

import logging
import os
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FrameType

import grpc
import yaml
from syntara_plugin.runtime import (
    ContainerRuntimeService,
    InstalledStepManifest,
    StepBindings,
    StepDescriptor,
    step_registry_from_bindings,
)
from syntara_plugin.runtime.metadata import probe_runtime_components
from syntara_plugin.runtime.protocol import container_pb2_grpc

from syntara_node_http_request import HttpRequestStep

STEP_IDENTITY = "syntara.http-request.http-request"
_TLS_CERTIFICATE = "SYNTARA_RUNTIME_GRPC_TLS_CERT"
_TLS_KEY = "SYNTARA_RUNTIME_GRPC_TLS_KEY"
_TLS_CLIENT_CA = "SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA"
_DEFAULT_GRPC_ADDRESS = "0.0.0.0:50051"


def create_bindings(manifest_path: Path | None = None) -> StepBindings:
    """Build the exact installed bindings used by the container entrypoint."""
    if manifest_path is None:
        manifest_path = Path(__file__).parent / "manifest.yaml"
        if not manifest_path.exists():
            manifest_path = Path(__file__).parents[2] / "manifest.yaml"
    with manifest_path.open() as f:
        manifest_doc = yaml.safe_load(f)

    # Create installed step manifest from the loaded document
    installed_step = InstalledStepManifest.from_manifest(
        step_identity=STEP_IDENTITY,
        manifest=manifest_doc,
        assets={},  # No external assets for inline schemas
        credential_targets=[
            yaml.safe_load((Path(__file__).parent / target).read_text())
            for target in ("integration.yaml", "bearer-credential.yaml")
        ],
    )

    # Bind using the installed Step manifest
    bindings = StepBindings()
    step = HttpRequestStep()
    descriptor = StepDescriptor.for_installed_step(step, installed_step)
    bindings.bind(descriptor, step)

    return bindings


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    registry = step_registry_from_bindings(create_bindings())
    runtime_components = probe_runtime_components(
        ({"name": "python", "executable": sys.executable},)
    )
    service = ContainerRuntimeService(registry, runtime_components=runtime_components)

    # Reserve enough threads so Cancel and Health RPCs can always get a thread,
    # even when the maximum number of concurrent Execute calls are in flight.
    server = grpc.server(ThreadPoolExecutor(max_workers=10))
    container_pb2_grpc.add_ContainerServiceServicer_to_server(  # type: ignore[no-untyped-call]
        service, server
    )
    credentials = grpc.ssl_server_credentials(
        [(_read_tls_file(_TLS_KEY), _read_tls_file(_TLS_CERTIFICATE))],
        root_certificates=_read_tls_file(_TLS_CLIENT_CA),
        require_client_auth=True,
    )
    address = os.environ.get("SYNTARA_RUNTIME_GRPC_ADDRESS", _DEFAULT_GRPC_ADDRESS).strip()
    if server.add_secure_port(address, credentials) == 0:
        message = "Could not bind the HTTP request step gRPC listener"
        raise RuntimeError(message)
    server.start()
    logging.info(
        "HTTP request step gRPC server started on %s (identity=%s)", address, STEP_IDENTITY
    )

    def _shutdown(sig: int, frame: FrameType | None) -> None:
        server.stop(5)

    signal.signal(signal.SIGTERM, _shutdown)
    try:
        server.wait_for_termination()
    finally:
        service.shutdown()


def _read_tls_file(environment_variable: str) -> bytes:
    """Read one required, EP-mounted gRPC TLS file without exposing its contents."""
    configured_path = os.environ.get(environment_variable, "").strip()
    if not configured_path:
        raise RuntimeError(f"{environment_variable} must name a mounted TLS file")
    try:
        return Path(configured_path).read_bytes()
    except OSError as error:
        raise RuntimeError(
            f"Could not read the mounted TLS file in {environment_variable}"
        ) from error


if __name__ == "__main__":
    main()
