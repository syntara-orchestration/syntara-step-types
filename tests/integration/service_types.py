"""Types shared by integration fixtures and image-level tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from syntara_plugin.runtime.protocol import container_pb2_grpc

TEST_BEARER_TOKEN = "image-callback-token"
AAP_TEST_TOKEN = "aap-image-callback-token"


@dataclass(frozen=True)
class ImageServices:
    http: container_pb2_grpc.ContainerServiceStub
    python: container_pb2_grpc.ContainerServiceStub
    bash: container_pb2_grpc.ContainerServiceStub
    aap_wf: container_pb2_grpc.ContainerServiceStub
    ao_task_agent: container_pb2_grpc.ContainerServiceStub
    ao_task_agent_revision_id: str
    upstream_url: str
    https_upstream_url: str
    runtime_state_directory: Path
    aap_upstream_url: str
    aap_ca_certificate: str
    aap_container_name: str
    aap_upstream_container_name: str
