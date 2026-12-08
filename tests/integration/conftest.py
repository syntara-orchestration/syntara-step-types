"""Fixtures that exercise SDK-built step images through their gRPC front doors."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path

import grpc
import pytest
from syntara_plugin.runtime.protocol import container_pb2, container_pb2_grpc

from tests.integration.helpers import copy_runtime_tls_material
from tests.integration.service_types import AAP_TEST_TOKEN, TEST_BEARER_TOKEN, ImageServices
from tests.support.step_type_artifacts import (
    ARTIFACTS,
    PLUGINS,
    load_inventory,
    load_workload_image,
    resolved_execution_for_plugin,
)

_PODMAN = "podman"
_UPSTREAM_IP = "8.254.250.2"
_UPSTREAM_URL = "http://upstream.example:8000"
_UPSTREAM_SOURCE = Path(__file__).with_name("http_upstream.py").read_text(encoding="utf-8")
_AAP_UPSTREAM_IP = "8.254.250.3"
_AAP_UPSTREAM_URL = "https://upstream.example:8443"
_AAP_UPSTREAM_SOURCE = Path(__file__).with_name("aap_upstream.py").read_text(encoding="utf-8")


def _command(command: list[str], *, timeout: float = 45) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"Could not run {' '.join(command)}: {error}") from error
    if result.returncode:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(command)}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result.stdout.strip()


def _build_production_agent_image(run_id: str, platform: str) -> str:
    """Build the same AO agent image path used by the Konflux Containerfile task."""
    repository_root = Path(__file__).resolve().parents[2]
    image_reference = f"localhost/syntara-test-ao-task-agent:{run_id}"
    command = [
        _PODMAN,
        "build",
        "--platform",
        platform,
        "--tag",
        image_reference,
        "--file",
        str(repository_root / "ao-task-agent" / "Containerfile"),
        str(repository_root),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=1200,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("Could not build the AO agent production Containerfile.") from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"AO agent production image build failed: {detail}")
    return image_reference


def _remove_image(image_reference: str) -> None:
    subprocess.run(
        [_PODMAN, "image", "rm", "--ignore", image_reference],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _container_logs(name: str) -> str:
    result = subprocess.run(
        [_PODMAN, "logs", name], capture_output=True, text=True, timeout=15, check=False
    )
    return (result.stdout + result.stderr).strip() or "<no container logs>"


def _container_state(name: str) -> str:
    result = subprocess.run(
        [_PODMAN, "inspect", "--format", "{{.State.Status}}", name],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return result.stdout.strip() or result.stderr.strip() or "unknown"


def _save_diagnostics(names: list[str], build_id: str, reason: str) -> Path:
    diagnostic_dir = ARTIFACTS / "diagnostics" / f"{build_id}-{uuid.uuid4().hex[:8]}"
    diagnostic_dir.mkdir(parents=True, exist_ok=True)
    (diagnostic_dir / "failure.txt").write_text(reason + "\n", encoding="utf-8")
    for name in names:
        state = _container_state(name)
        (diagnostic_dir / f"{name}.state.txt").write_text(state + "\n", encoding="utf-8")
        (diagnostic_dir / f"{name}.log").write_text(_container_logs(name), encoding="utf-8")
    return diagnostic_dir


def _published_port(name: str, container_port: int) -> int:
    result = _command([_PODMAN, "port", name, f"{container_port}/tcp"])
    for line in result.splitlines():
        match = re.search(r"(?:127\.0\.0\.1|localhost|\[::1\]):(\d+)$", line.strip())
        if match:
            return int(match.group(1))
    raise RuntimeError(f"Podman returned an unexpected published port for {name}: {result!r}")


def _wait_upstream(name: str, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    last_error = "upstream has not started"
    while time.monotonic() < deadline:
        result = subprocess.run(
            [
                _PODMAN,
                "exec",
                name,
                "python3.12",
                "-c",
                "import socket; "
                "[socket.create_connection(('127.0.0.1', port), timeout=1).close() "
                "for port in (8000, 8443)]",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode == 0:
            return
        last_error = (result.stderr or result.stdout).strip() or "connection refused"
        if _container_state(name) not in {"running", "unknown"}:
            break
        time.sleep(0.25)
    raise RuntimeError(
        f"Controlled upstream {name} did not start: {last_error}\n"
        f"container logs:\n{_container_logs(name)}"
    )


def _create_test_tls_certificate(directory: Path) -> tuple[Path, Path]:
    certificate = directory / "upstream.crt"
    private_key = directory / "upstream.key"
    result = subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(private_key),
            "-out",
            str(certificate),
            "-days",
            "2",
            "-subj",
            "/CN=upstream.example",
            "-addext",
            "subjectAltName=DNS:upstream.example",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Could not create the integration TLS certificate: {result.stderr}")
    # The test upstream runs as UID 65532 from the script-python image. OpenSSL
    # creates its private key as 0600, which that container user cannot read
    # through the bind mount. This key is generated for this test run only.
    private_key.chmod(0o644)
    return certificate, private_key


def _create_runtime_mtls_material(directory: Path) -> tuple[Path, Path, Path, Path, Path]:
    """Create short-lived server and client certificates for script image tests."""
    ca_certificate = directory / "client-ca.crt"
    ca_key = directory / "runtime-ca.key"
    server_certificate = directory / "server.crt"
    server_key = directory / "server.key"
    client_certificate = directory / "client.crt"
    client_key = directory / "client.key"

    commands = [
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(ca_key),
            "-out",
            str(ca_certificate),
            "-days",
            "2",
            "-subj",
            "/CN=syntara-runtime-test-ca",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
        ],
    ]
    for identity, key, certificate, extensions in (
        (
            "localhost",
            server_key,
            server_certificate,
            "subjectAltName=DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n",
        ),
        (
            "syntara-runtime-test-client",
            client_key,
            client_certificate,
            "extendedKeyUsage=clientAuth\n",
        ),
    ):
        request = directory / f"{identity}.csr"
        extension_file = directory / f"{identity}.ext"
        extension_file.write_text(f"[extensions]\n{extensions}", encoding="utf-8")
        commands.extend(
            [
                [
                    "openssl",
                    "req",
                    "-new",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(request),
                    "-subj",
                    f"/CN={identity}",
                ],
                [
                    "openssl",
                    "x509",
                    "-req",
                    "-in",
                    str(request),
                    "-CA",
                    str(ca_certificate),
                    "-CAkey",
                    str(ca_key),
                    "-CAcreateserial",
                    "-out",
                    str(certificate),
                    "-days",
                    "2",
                    "-extfile",
                    str(extension_file),
                    "-extensions",
                    "extensions",
                ],
            ]
        )

    for command in commands:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
        if result.returncode:
            raise RuntimeError(f"Could not create step runtime mTLS material: {result.stderr}")
    # Step containers run as UID 65532 and need to read the projected key.
    for private_key in (server_key, client_key):
        private_key.chmod(0o644)
    return ca_certificate, server_certificate, server_key, client_certificate, client_key


def _wait_ready(
    name: str,
    port: int,
    channel_credentials: grpc.ChannelCredentials,
    timeout: float = 40,
) -> tuple[grpc.Channel, container_pb2_grpc.ContainerServiceStub]:
    channel = grpc.secure_channel(f"127.0.0.1:{port}", channel_credentials)
    stub = container_pb2_grpc.ContainerServiceStub(channel)
    deadline = time.monotonic() + timeout
    last_error = "gRPC Health has not responded"
    while time.monotonic() < deadline:
        try:
            response = stub.Health(container_pb2.HealthRequest(), timeout=2)
            if response.ready:
                return channel, stub
            last_error = "gRPC Health returned not-ready"
        except grpc.RpcError as error:
            last_error = f"{error.code().name}: {error.details()}"
        if _container_state(name) not in {"running", "unknown"}:
            break
        time.sleep(0.4)
    channel.close()
    raise RuntimeError(
        f"Container {name} did not become gRPC-ready on 127.0.0.1:{port}; "
        f"state={_container_state(name)}, last error={last_error}\n"
        f"container logs:\n{_container_logs(name)}"
    )


@pytest.fixture(scope="session")
def image_services(request: pytest.FixtureRequest) -> Iterator[ImageServices]:
    inventory = load_inventory()
    run_id = uuid.uuid4().hex[:10]
    network = f"syntara-step-test-{run_id}"
    upstream_network = f"{network}-upstream"
    names: list[str] = []
    channels: list[grpc.Channel] = []
    created_networks: list[str] = []

    with (
        ExitStack() as loaded_images,
        tempfile.TemporaryDirectory(prefix="syntara-http-tls-") as tls_directory,
        tempfile.TemporaryDirectory(prefix="syntara-runtime-state-") as runtime_state_directory,
    ):
        images = {
            plugin: loaded_images.enter_context(load_workload_image(plugin, inventory))
            for plugin in PLUGINS
            if plugin != "ao-task-agent"
        }
        images["ao-task-agent"] = _build_production_agent_image(run_id, str(inventory["platform"]))
        loaded_images.callback(_remove_image, images["ao-task-agent"])
        try:
            runtime_state_path = Path(runtime_state_directory)
            runtime_state_path.chmod(0o777)
            certificate, private_key = _create_test_tls_certificate(Path(tls_directory))
            runtime_material_directory = Path(tls_directory) / "runtime-material"
            runtime_material_directory.mkdir()
            (
                runtime_ca,
                runtime_server_certificate,
                runtime_server_key,
                runtime_client_certificate,
                runtime_client_key,
            ) = _create_runtime_mtls_material(runtime_material_directory)
            runtime_tls_directory = Path(tls_directory) / "runtime-grpc"
            copy_runtime_tls_material(
                (runtime_server_certificate, runtime_server_key, runtime_ca),
                runtime_tls_directory,
            )
            _command([_PODMAN, "network", "create", network])
            created_networks.append(network)
            _command(
                [
                    _PODMAN,
                    "network",
                    "create",
                    "--internal",
                    "--subnet",
                    "8.254.250.0/24",
                    upstream_network,
                ]
            )
            created_networks.append(upstream_network)
            upstream_name = f"syntara-test-upstream-{run_id}"
            names.append(upstream_name)
            _command(
                [
                    _PODMAN,
                    "run",
                    "--detach",
                    "--name",
                    upstream_name,
                    "--network",
                    upstream_network,
                    "--volume",
                    f"{certificate}:/tmp/upstream.crt:ro,Z",
                    "--volume",
                    f"{private_key}:/tmp/upstream.key:ro,Z",
                    "--env",
                    "TLS_CERT_FILE=/tmp/upstream.crt",
                    "--env",
                    "TLS_KEY_FILE=/tmp/upstream.key",
                    "--env",
                    f"EXPECTED_BEARER_TOKEN={TEST_BEARER_TOKEN}",
                    "--ip",
                    _UPSTREAM_IP,
                    "--entrypoint",
                    "python3.12",
                    images["script-python"],
                    "-u",
                    "-c",
                    _UPSTREAM_SOURCE,
                ]
            )
            _wait_upstream(upstream_name)

            aap_upstream_name = f"syntara-test-aap-upstream-{run_id}"
            names.append(aap_upstream_name)
            _command(
                [
                    _PODMAN,
                    "run",
                    "--detach",
                    "--name",
                    aap_upstream_name,
                    "--network",
                    upstream_network,
                    "--volume",
                    f"{certificate}:/tmp/upstream.crt:ro,Z",
                    "--volume",
                    f"{private_key}:/tmp/upstream.key:ro,Z",
                    "--env",
                    "TLS_CERT_FILE=/tmp/upstream.crt",
                    "--env",
                    "TLS_KEY_FILE=/tmp/upstream.key",
                    "--env",
                    f"AAP_TEST_TOKEN={AAP_TEST_TOKEN}",
                    "--ip",
                    _AAP_UPSTREAM_IP,
                    "--entrypoint",
                    "python3.12",
                    images["script-python"],
                    "-u",
                    "-c",
                    _AAP_UPSTREAM_SOURCE,
                ]
            )
            _wait_upstream(aap_upstream_name)

            stubs: dict[str, container_pb2_grpc.ContainerServiceStub] = {}
            aap_container_name = ""
            ao_task_agent_revision_id = ""
            for plugin in PLUGINS:
                name = f"syntara-test-{plugin}-{run_id}"
                names.append(name)
                command = [
                    _PODMAN,
                    "run",
                    "--detach",
                    "--name",
                    name,
                    "--network",
                    network,
                    "--publish",
                    "127.0.0.1::50051",
                ]
                client_credentials: grpc.ChannelCredentials | None = None
                command.extend(
                    [
                        "--volume",
                        f"{runtime_tls_directory}:/run/secrets/runtime-grpc:ro",
                        "--env",
                        "SYNTARA_RUNTIME_GRPC_TLS_CERT=/run/secrets/runtime-grpc/server.crt",
                        "--env",
                        "SYNTARA_RUNTIME_GRPC_TLS_KEY=/run/secrets/runtime-grpc/server.key",
                        "--env",
                        "SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA=/run/secrets/runtime-grpc/client-ca.crt",
                    ]
                )
                if plugin in {"script-python", "script-bash"}:
                    command.extend(
                        [
                            "--volume",
                            f"{runtime_state_path}:/tmp/runtime-test:rw",
                        ]
                    )
                if plugin == "ao-task-agent":
                    resolved_document, ao_task_agent_revision_id = resolved_execution_for_plugin(
                        plugin, inventory
                    )
                    resolved_directory = runtime_state_path / "ao-task-agent-runtime"
                    resolved_directory.mkdir(mode=0o755)
                    resolved_file = resolved_directory / "resolved.json"
                    resolved_file.write_text(
                        json.dumps(resolved_document, sort_keys=True),
                        encoding="utf-8",
                    )
                    resolved_file.chmod(0o444)
                    command.extend(
                        [
                            "--volume",
                            f"{resolved_directory}:/run/syntara:ro",
                            "--env",
                            "SYNTARA_RESOLVED_EXECUTION=/run/syntara/resolved.json",
                        ]
                    )
                client_credentials = grpc.ssl_channel_credentials(
                    root_certificates=runtime_ca.read_bytes(),
                    private_key=runtime_client_key.read_bytes(),
                    certificate_chain=runtime_client_certificate.read_bytes(),
                )
                if plugin == "http-request":
                    command.extend(["--add-host", f"upstream.example:{_UPSTREAM_IP}"])
                if plugin == "aap-wf":
                    # The fake AAP gateway answers for upstream.example on the
                    # shared internal network, at its own IP.
                    command.extend(["--add-host", f"upstream.example:{_AAP_UPSTREAM_IP}"])
                command.append(images[plugin])
                _command(command)
                if plugin == "http-request":
                    user_id = _command([_PODMAN, "exec", name, "id", "-u"]).strip()
                    if user_id != "65532":
                        raise RuntimeError(
                            f"HTTP workload must run as UID 65532, got UID {user_id!r}"
                        )
                    _command([_PODMAN, "network", "connect", upstream_network, name])
                    _command([_PODMAN, "cp", str(certificate), f"{name}:/tmp/upstream-ca.crt"])
                    # The workload itself runs as UID 65532. Use root only for
                    # this test setup step because certifi's bundled CA file is
                    # root-owned in the image; the HTTP server stays non-root.
                    _command(
                        [
                            _PODMAN,
                            "exec",
                            "--user",
                            "0",
                            name,
                            "python3.12",
                            "-c",
                            "import certifi; from pathlib import Path; "
                            "bundle=Path(certifi.where()); "
                            "bundle.write_bytes(bundle.read_bytes()+b'\\n'+"
                            "Path('/tmp/upstream-ca.crt').read_bytes())",
                        ]
                    )
                if plugin == "aap-wf":
                    user_id = _command([_PODMAN, "exec", name, "id", "-u"]).strip()
                    if user_id != "65532":
                        raise RuntimeError(
                            f"AAP workload must run as UID 65532, got UID {user_id!r}"
                        )
                    _command([_PODMAN, "network", "connect", upstream_network, name])
                    aap_container_name = name
                port = _published_port(name, 50051)
                channel, stubs[plugin] = _wait_ready(
                    name, port, channel_credentials=client_credentials
                )
                channels.append(channel)

            yield ImageServices(
                http=stubs["http-request"],
                python=stubs["script-python"],
                bash=stubs["script-bash"],
                aap_wf=stubs["aap-wf"],
                ao_task_agent=stubs["ao-task-agent"],
                ao_task_agent_revision_id=ao_task_agent_revision_id,
                upstream_url=_UPSTREAM_URL,
                https_upstream_url="https://upstream.example:8443",
                runtime_state_directory=runtime_state_path,
                aap_upstream_url=_AAP_UPSTREAM_URL,
                aap_ca_certificate=certificate.read_text(encoding="utf-8"),
                aap_container_name=aap_container_name,
                aap_upstream_container_name=aap_upstream_name,
            )
        except BaseException as error:
            diagnostic_dir = _save_diagnostics(
                names, str(inventory.get("buildId", "unknown")), str(error)
            )
            print(f"Integration diagnostics saved to {diagnostic_dir}")
            raise
        finally:
            for channel in channels:
                channel.close()

            if request.session.testsfailed:
                diagnostic_dir = _save_diagnostics(
                    names,
                    str(inventory.get("buildId", "unknown")),
                    f"{request.session.testsfailed} integration test(s) failed",
                )
                print(f"Integration diagnostics saved to {diagnostic_dir}")

            for name in reversed(names):
                subprocess.run(
                    [_PODMAN, "rm", "--force", name],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
            for network_name in reversed(created_networks):
                subprocess.run(
                    [_PODMAN, "network", "rm", network_name],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )


@pytest.fixture(scope="session")
def http_stub(image_services: ImageServices) -> container_pb2_grpc.ContainerServiceStub:
    return image_services.http


@pytest.fixture(scope="session")
def python_script_stub(image_services: ImageServices) -> container_pb2_grpc.ContainerServiceStub:
    return image_services.python


@pytest.fixture(scope="session")
def bash_script_stub(image_services: ImageServices) -> container_pb2_grpc.ContainerServiceStub:
    return image_services.bash


@pytest.fixture(scope="session")
def test_upstream(image_services: ImageServices) -> str:
    return image_services.upstream_url


@pytest.fixture(scope="session")
def aap_wf_stub(image_services: ImageServices) -> container_pb2_grpc.ContainerServiceStub:
    return image_services.aap_wf


@pytest.fixture(scope="session")
def aap_environment(image_services: ImageServices) -> dict[str, object]:
    """The runtime_context every AAP Workflow invocation needs in tests."""
    return {
        "aapEndpoint": image_services.aap_upstream_url,
        "aapVerifySsl": True,
        "aapCaCertificate": image_services.aap_ca_certificate,
    }
