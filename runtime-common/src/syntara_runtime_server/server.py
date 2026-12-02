"""Serve SDK container runtimes over mutually authenticated gRPC."""

from __future__ import annotations

import logging
import os
import signal
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FrameType

import grpc
from syntara_plugin.runtime import ContainerRuntimeService, StepRegistry
from syntara_plugin.runtime.metadata import probe_runtime_components
from syntara_plugin.runtime.protocol import container_pb2_grpc

_TLS_CERTIFICATE = "SYNTARA_RUNTIME_GRPC_TLS_CERT"
_TLS_KEY = "SYNTARA_RUNTIME_GRPC_TLS_KEY"
_TLS_CLIENT_CA = "SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA"
_GRPC_ADDRESS = "SYNTARA_RUNTIME_GRPC_ADDRESS"
_DEFAULT_GRPC_ADDRESS = "0.0.0.0:50051"


def serve_container_runtime(
    step_identity: str,
    registry: StepRegistry,
    *,
    runtime_component_declarations: Sequence[Mapping[str, str]],
) -> None:
    """Start an SDK ContainerService with runtime probes and required mTLS."""
    logging.basicConfig(level=logging.INFO)
    runtime_components = probe_runtime_components(runtime_component_declarations)
    service = ContainerRuntimeService(registry, runtime_components=runtime_components)
    credentials = grpc.ssl_server_credentials(
        [(_read_tls_file(_TLS_KEY), _read_tls_file(_TLS_CERTIFICATE))],
        root_certificates=_read_tls_file(_TLS_CLIENT_CA),
        require_client_auth=True,
    )
    server = grpc.server(ThreadPoolExecutor(max_workers=10))
    container_pb2_grpc.add_ContainerServiceServicer_to_server(  # type: ignore[no-untyped-call]
        service, server
    )
    address = os.environ.get(_GRPC_ADDRESS, _DEFAULT_GRPC_ADDRESS).strip()
    if server.add_secure_port(address, credentials) == 0:
        message = "Could not bind the container runtime gRPC listener"
        raise RuntimeError(message)
    server.start()
    logging.info(
        "Container runtime gRPC server started on %s (identity=%s)", address, step_identity
    )

    def _shutdown(_sig: int, _frame: FrameType | None) -> None:
        server.stop(5)

    signal.signal(signal.SIGTERM, _shutdown)
    try:
        server.wait_for_termination()
    finally:
        service.shutdown()


def _read_tls_file(environment_variable: str) -> bytes:
    """Read an EP-mounted TLS file without exposing its contents."""
    configured_path = os.environ.get(environment_variable, "").strip()
    if not configured_path:
        message = f"{environment_variable} must name a mounted TLS file"
        raise RuntimeError(message)
    try:
        return Path(configured_path).read_bytes()
    except OSError as error:
        message = f"Could not read the mounted TLS file in {environment_variable}"
        raise RuntimeError(message) from error
