"""Assert that an SDK-built archive matches its source plugin and runtime binding."""

from __future__ import annotations

import argparse
import json
import os
import re
import tarfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from syntara_plugin.sdk.runtime_binding_archive import read_runtime_binding_archive
from syntara_plugin.sdk.workload import workload_archive_digest

_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE_REFERENCE = re.compile(r"^(.+)@(sha256:[0-9a-f]{64})$")
_PLUGIN_MANIFEST_MEDIA_TYPE = "application/vnd.syntara.plugin.manifest.v1+yaml"
_PLUGIN_DIRECTORIES = {
    name: Path(name)
    for name in (
        "http-request",
        "script-python",
        "script-bash",
        "aap-wf",
        "ao-task-agent",
        "aap-job-template",
    )
}


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def _within(root: Path, relative_path: str) -> Path:
    resolved_root = root.resolve(strict=True)
    resolved_path = (resolved_root / relative_path).resolve(strict=True)
    if not resolved_path.is_relative_to(resolved_root):
        raise ValueError(f"path must stay within {resolved_root}: {relative_path}")
    return resolved_path


def _artifact_path(artifact_root: Path, path_value: str | Path, label: str) -> Path:
    resolved_root = artifact_root.resolve(strict=True)
    candidate = Path(os.path.abspath(path_value))
    if not candidate.is_relative_to(resolved_root):
        raise ValueError(f"{label} escapes the isolated build directory")
    resolved_candidate = candidate.resolve(strict=True)
    if not resolved_candidate.is_relative_to(resolved_root):
        raise ValueError(f"{label} escapes the isolated build directory")
    return resolved_candidate


def _read_yaml(plugin_directory: Path, relative_path: str) -> dict[str, Any]:
    path = _within(plugin_directory, relative_path)
    return _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), relative_path)


def _read_json_blob(archive: tarfile.TarFile, descriptor: dict[str, Any]) -> dict[str, Any]:
    digest = descriptor.get("digest")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ValueError("archive contains an invalid SHA-256 descriptor")
    member = archive.extractfile(f"blobs/sha256/{digest.removeprefix('sha256:')}")
    if member is None:
        raise ValueError(f"archive is missing descriptor blob {digest}")
    return _mapping(json.loads(member.read()), f"archive blob {digest}")


def _expected_target_identities(plugin_directory: Path, plugin: dict[str, Any]) -> set[str]:
    metadata = _mapping(plugin.get("metadata"), "plugin metadata")
    namespace = metadata.get("namespace")
    plugin_name = metadata.get("name")
    spec = _mapping(plugin.get("spec"), "plugin spec")
    targets = spec.get("targets")
    if not isinstance(namespace, str) or not isinstance(plugin_name, str):
        raise ValueError("source plugin needs a namespace and name")
    if not isinstance(targets, list) or not targets:
        raise ValueError("source plugin needs at least one target")

    return {
        _target_identity(plugin_directory, target_path, namespace, plugin_name)
        for target_path in targets
    }


def _target_identity(
    plugin_directory: Path,
    target_path: Any,
    namespace: str,
    plugin_name: str,
) -> str:
    if not isinstance(target_path, str):
        raise ValueError("source plugin target paths must be strings")
    action = _read_yaml(plugin_directory, target_path)
    action_metadata = _mapping(action.get("metadata"), f"{target_path} metadata")
    action_name = action_metadata.get("name")
    if not isinstance(action_name, str):
        raise ValueError(f"{target_path} must have a target name")
    return f"{namespace}.{plugin_name}.{action_name}"


def _source_configuration(
    plugin_directory: Path,
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    source_plugin = _read_yaml(plugin_directory, "plugin.yaml")
    settings = _read_yaml(plugin_directory, "syntara-plugin.yaml")
    metadata = _mapping(source_plugin.get("metadata"), "source plugin metadata")
    spec = _mapping(source_plugin.get("spec"), "source plugin spec")
    workloads = _mapping(spec.get("workloads"), "source plugin workloads")
    if len(workloads) != 1:
        raise ValueError("source plugin must declare exactly one workload")
    workload_id = next(iter(workloads))

    registry = _mapping(settings.get("registry"), "plugin registry settings")
    origin = registry.get("origin")
    repository = registry.get("workloadRepository")
    if not isinstance(origin, str) or not isinstance(repository, str):
        raise ValueError("plugin settings must declare registry origin and workload repository")
    expected_repository = f"{urlparse(origin).netloc}/{repository}"
    return source_plugin, metadata, workload_id, expected_repository


def _workload_image(
    build_result: dict[str, Any],
    workload_id: str,
    expected_repository: str,
    artifact_root: Path,
) -> tuple[str, Path]:
    images = build_result.get("images")
    if not isinstance(images, list):
        raise ValueError("SDK build result has no workload images")
    entry = next(
        (
            image
            for image in images
            if isinstance(image, dict) and image.get("workload") == workload_id
        ),
        None,
    )
    if not isinstance(entry, dict):
        raise ValueError(f"build result has no image for workload {workload_id!r}")
    image_reference = entry.get("reference")
    if not isinstance(image_reference, str):
        raise ValueError(f"build result has an unexpected workload image: {image_reference!r}")
    match = _IMAGE_REFERENCE.fullmatch(image_reference)
    if match is None or match.group(1) != expected_repository:
        raise ValueError(f"build result has an unexpected workload image: {image_reference!r}")
    image_archive_value = entry.get("archive")
    if not isinstance(image_archive_value, str):
        raise ValueError("SDK build result does not identify the workload archive")
    image_archive = _artifact_path(artifact_root, image_archive_value, "SDK workload archive")
    if workload_archive_digest(image_archive) != match.group(2):
        raise ValueError("SDK workload archive digest does not match its immutable reference")
    return image_reference, image_archive


def _build_results(
    build_path: Path,
    inspect_path: Path,
    archive_path: Path,
    artifact_root: Path,
    workload_id: str,
    expected_repository: str,
) -> tuple[dict[str, Any], dict[str, Any], str, Path, Path]:
    artifact_root = artifact_root.resolve(strict=True)
    build_path = _artifact_path(artifact_root, build_path, "SDK build result")
    inspect_path = _artifact_path(artifact_root, inspect_path, "SDK inspect result")
    archive_path = _artifact_path(artifact_root, archive_path, "plugin archive")
    build_result = _mapping(json.loads(build_path.read_text(encoding="utf-8")), "build result")
    inspect_result = _mapping(
        json.loads(inspect_path.read_text(encoding="utf-8")), "inspect result"
    )

    artifact_digest = build_result.get("pluginArtifactDigest")
    if not isinstance(artifact_digest, str) or not _SHA256.fullmatch(artifact_digest):
        raise ValueError("SDK build result has an invalid artifact digest")
    image_reference, image_archive = _workload_image(
        build_result, workload_id, expected_repository, artifact_root
    )
    if inspect_result.get("artifactDigest") != artifact_digest:
        raise ValueError("inspect result does not match the artifact produced by build")
    return build_result, inspect_result, image_reference, image_archive, archive_path


def _archived_plugin_descriptor(
    artifact_root: Path, archive_path: str | Path
) -> tuple[dict[str, Any], str]:
    safe_archive_path = _artifact_path(artifact_root, archive_path, "plugin archive")
    with tarfile.open(safe_archive_path, mode="r:*") as archive:
        index_file = archive.extractfile("index.json")
        if index_file is None:
            raise ValueError("archive is missing its OCI index")
        index = _mapping(json.loads(index_file.read()), "OCI index")
        manifests = index.get("manifests")
        if not isinstance(manifests, list) or len(manifests) != 1:
            raise ValueError("archive must contain exactly one plugin artifact")
        manifest = _read_json_blob(archive, _mapping(manifests[0], "OCI manifest descriptor"))
        layers = manifest.get("layers")
        if not isinstance(layers, list):
            raise ValueError("archive OCI manifest has no layers")
        plugin_descriptor_ref = next(
            (
                layer
                for layer in layers
                if isinstance(layer, dict) and layer.get("mediaType") == _PLUGIN_MANIFEST_MEDIA_TYPE
            ),
            None,
        )
        if plugin_descriptor_ref is None:
            raise ValueError("archive is missing its plugin descriptor")
        plugin_descriptor = _read_json_blob(archive, plugin_descriptor_ref)
        descriptor_digest = plugin_descriptor_ref.get("digest")
    if not isinstance(descriptor_digest, str) or not _SHA256.fullmatch(descriptor_digest):
        raise ValueError("archive plugin descriptor has an invalid digest")
    return plugin_descriptor, descriptor_digest


def _assert_plugin_identity(
    plugin_directory: Path,
    source_plugin: dict[str, Any],
    plugin_descriptor: dict[str, Any],
) -> None:
    source_metadata = _mapping(source_plugin.get("metadata"), "source plugin metadata")
    archived_metadata = _mapping(plugin_descriptor.get("metadata"), "archived plugin metadata")
    for key in ("namespace", "name", "version"):
        if archived_metadata.get(key) != source_metadata.get(key):
            raise ValueError(f"archive plugin metadata {key!r} differs from plugin.yaml")

    archived_spec = _mapping(plugin_descriptor.get("spec"), "archived plugin spec")
    archived_targets = archived_spec.get("targets")
    if not isinstance(archived_targets, list):
        raise ValueError("archive plugin descriptor has no targets")
    actual_identities = {
        _mapping(target, "archived target").get("identity") for target in archived_targets
    }
    if actual_identities != _expected_target_identities(plugin_directory, source_plugin):
        raise ValueError("archive target identities differ from plugin.yaml")


def _assert_workload_image(
    source_plugin: dict[str, Any], plugin_descriptor: dict[str, Any]
) -> None:
    # The plugin archive names the workload; the image digest lives in the RuntimeBinding.
    source_spec = _mapping(source_plugin.get("spec"), "source plugin spec")
    workload_id = next(iter(_mapping(source_spec.get("workloads"), "source plugin workloads")))
    archived_spec = _mapping(plugin_descriptor.get("spec"), "archived plugin spec")
    archived_workloads = _mapping(archived_spec.get("workloads"), "archived workloads")
    _mapping(archived_workloads.get(workload_id), "archived workload")


def _assert_binding_archive(
    plugin_archive: Path,
    build_result: dict[str, Any],
    workload_id: str,
    image_reference: str,
) -> None:
    """Tie the RuntimeBinding archive to the build result and its image."""
    recorded = build_result.get("bindingArchive")
    if not isinstance(recorded, str) or not Path(recorded).name:
        raise ValueError("build result does not name a runtime binding archive")
    recorded_name = Path(recorded).name
    if not re.fullmatch(r"runtime-bindings-[0-9a-f]{64}\.oci\.tar", recorded_name):
        raise ValueError("build result names an invalid runtime binding archive")
    archive_matches = [
        candidate
        for candidate in plugin_archive.parent.glob("runtime-bindings-*.oci.tar")
        if candidate.name == recorded_name
    ]
    if len(archive_matches) != 1:
        raise ValueError("build result runtime binding archive is missing from the build directory")
    archive_path = archive_matches[0]
    artifact = read_runtime_binding_archive(archive_path)
    if artifact.binding_document.descriptor.digest != build_result.get("bindingDocumentDigest"):
        raise ValueError("runtime binding document digest differs from the build result")
    document = _mapping(json.loads(artifact.binding_document.content), "runtime binding document")
    spec = _mapping(document.get("spec"), "runtime binding spec")
    plugin_link = _mapping(spec.get("plugin"), "runtime binding plugin link")
    if plugin_link.get("digest") != build_result.get("pluginArtifactDigest"):
        raise ValueError("runtime binding does not reference the built plugin artifact")
    binding = _mapping(
        _mapping(spec.get("workloads"), "runtime binding workloads").get(workload_id),
        "runtime binding workload",
    )
    options = binding.get("options")
    if not isinstance(options, list) or not options:
        raise ValueError("runtime binding workload has no image options")
    default_name = binding.get("default")
    default_option = next(
        (
            option
            for option in options
            if isinstance(option, dict) and option.get("name") == default_name
        ),
        None,
    )
    if not isinstance(default_option, dict) or default_option.get("image") != image_reference:
        raise ValueError("runtime binding default image differs from the SDK build result")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plugin", choices=tuple(_PLUGIN_DIRECTORIES))
    parser.add_argument("--build-result", type=Path, required=True)
    parser.add_argument("--inspect-result", type=Path, required=True)
    parser.add_argument("--plugin-archive", type=Path, required=True)
    parser.add_argument("--artifact-root", type=Path, required=True)
    args = parser.parse_args()

    plugin_directory = _within(Path.cwd(), str(_PLUGIN_DIRECTORIES[args.plugin]))
    source_plugin, _, workload_id, expected_repository = _source_configuration(plugin_directory)
    build_result, inspect_result, image_reference, _, plugin_archive = _build_results(
        args.build_result,
        args.inspect_result,
        args.plugin_archive,
        args.artifact_root,
        workload_id,
        expected_repository,
    )
    plugin_descriptor, descriptor_digest = _archived_plugin_descriptor(
        args.artifact_root, args.plugin_archive
    )
    if inspect_result.get("compiledDigest") != descriptor_digest:
        raise ValueError("inspect result does not match the archived plugin descriptor")
    _assert_plugin_identity(plugin_directory, source_plugin, plugin_descriptor)
    _assert_workload_image(source_plugin, plugin_descriptor)
    _assert_binding_archive(plugin_archive, build_result, workload_id, image_reference)
    print(f"Verified {args.plugin}: {image_reference}")


if __name__ == "__main__":
    main()
