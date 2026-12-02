"""Shared container bootstrap for the language-specific script images."""

from __future__ import annotations

import logging
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import grpc
import yaml
from syntara_plugin.runtime import (
    ActionStep,
    ContainerRuntimeService,
    InstalledStepManifest,
    StepBindings,
    StepDescriptor,
    step_registry_from_bindings,
)
from syntara_plugin.runtime.metadata import probe_runtime_components
from syntara_plugin.runtime.protocol import container_pb2_grpc

_TLS_CERTIFICATE = "SYNTARA_RUNTIME_GRPC_TLS_CERT"
_TLS_KEY = "SYNTARA_RUNTIME_GRPC_TLS_KEY"
_TLS_CLIENT_CA = "SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA"
_GRPC_ADDRESS = "SYNTARA_RUNTIME_GRPC_ADDRESS"
_DEFAULT_GRPC_ADDRESS = "0.0.0.0:50051"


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
    logging.basicConfig(level=logging.INFO)
    registry = step_registry_from_bindings(bindings)
    runtime_component_declarations = (
        {"name": "python", "executable": sys.executable},
        *additional_runtime_components,
    )
    runtime_components = probe_runtime_components(runtime_component_declarations)
    service = ContainerRuntimeService(registry, runtime_components=runtime_components)
    tls_certificate = _read_tls_file(_TLS_CERTIFICATE)
    tls_key = _read_tls_file(_TLS_KEY)
    tls_client_ca = _read_tls_file(_TLS_CLIENT_CA)
    server = grpc.server(ThreadPoolExecutor(max_workers=10))
    container_pb2_grpc.add_ContainerServiceServicer_to_server(  # type: ignore[no-untyped-call]
        service, server
    )
    credentials = grpc.ssl_server_credentials(
        [(tls_key, tls_certificate)],
        root_certificates=tls_client_ca,
        require_client_auth=True,
    )
    address = os.environ.get(_GRPC_ADDRESS, _DEFAULT_GRPC_ADDRESS).strip()
    if server.add_secure_port(address, credentials) == 0:
        raise RuntimeError("Could not bind the script step gRPC listener")
    server.start()
    logging.info("Script step SDK gRPC server started on %s (identity=%s)", address, step_identity)

    def _shutdown(sig: int, frame: object) -> None:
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
