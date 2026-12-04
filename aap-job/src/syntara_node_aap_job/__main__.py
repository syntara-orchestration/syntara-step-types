"""Start the SDK ContainerService for the AAP job-template step."""

from __future__ import annotations

import logging
import os
import signal
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import FrameType

import grpc
from syntara_plugin.runtime import add_container_runtime_service, step_registry_from_bindings

from .runtime import create_bindings

GRPC_ADDRESS = "0.0.0.0:50051"


def _runtime_tls_credentials() -> grpc.ServerCredentials:
    """Build the workload-side mTLS identity mounted by the EP worker."""
    certificate = Path(os.environ["SYNTARA_RUNTIME_GRPC_TLS_CERT"]).read_bytes()
    private_key = Path(os.environ["SYNTARA_RUNTIME_GRPC_TLS_KEY"]).read_bytes()
    client_ca = Path(os.environ["SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA"]).read_bytes()
    return grpc.ssl_server_credentials(
        [(private_key, certificate)],
        root_certificates=client_ca,
        require_client_auth=True,
    )


def main() -> None:
    """Serve the installed AAP binding over the EP-authenticated gRPC channel."""
    logging.basicConfig(level=logging.INFO)
    registry = step_registry_from_bindings(create_bindings())
    server = grpc.server(ThreadPoolExecutor(max_workers=10))
    add_container_runtime_service(server, registry)
    address = os.environ.get("SYNTARA_RUNTIME_GRPC_ADDRESS", GRPC_ADDRESS)
    if not server.add_secure_port(address, _runtime_tls_credentials()):
        message = "could not bind the AAP job-template step's TLS gRPC listener"
        raise RuntimeError(message)
    server.start()
    logging.info("AAP job-template step server started on %s", address)

    def _shutdown(sig: int, frame: FrameType | None) -> None:
        server.stop(5)

    signal.signal(signal.SIGTERM, _shutdown)
    server.wait_for_termination()


if __name__ == "__main__":
    main()
