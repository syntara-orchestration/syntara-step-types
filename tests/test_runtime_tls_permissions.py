import os
import stat
from pathlib import Path

from tests.integration.helpers import copy_runtime_tls_material


def test_runtime_tls_material_permissions_are_umask_independent(tmp_path: Path) -> None:
    sources = (tmp_path / "server.crt", tmp_path / "server.key", tmp_path / "client-ca.crt")
    for source in sources:
        source.write_bytes(b"test material")

    destination = tmp_path / "runtime-grpc"
    old_umask = os.umask(0o077)
    try:
        copy_runtime_tls_material(sources, destination)
    finally:
        os.umask(old_umask)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o755
    for source in sources:
        copied = destination / source.name
        assert copied.read_bytes() == b"test material"
        assert stat.S_IMODE(copied.stat().st_mode) == 0o644
