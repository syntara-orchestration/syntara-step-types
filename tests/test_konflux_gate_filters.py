"""Drift checks: konflux-gate path filters vs Tekton pull-request CEL expressions.

The ``konflux-gate`` matrix in ``.github/workflows/ci.yml`` restates each
component's ``on-cel-expression`` path list so the gate can skip quickly on
pull requests that Tekton will not build. Tekton remains the authority: it
decides whether a component's pipeline starts. These tests assert the two
copies match for every component and target branch, so editing one without the
other fails CI instead of silently disabling a required gate.

Run with ``make konflux-gate-drift``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_TEKTON = _REPO_ROOT / ".tekton"
_BRANCHES = ("devel", "early-access")
_CEL_KEY = "pipelinesascode.tekton.dev/on-cel-expression"

_STARTS_WITH_RE = re.compile(r'x\.startsWith\("([^"]+)"\)')
_EQUALS_RE = re.compile(r'x\s*==\s*"([^"]+)"')
_PATH_CHANGED_RE = re.compile(r'"([^"]+)"\.pathChanged\(\)')


def _matrix_by_component() -> dict[str, dict[str, set[str]]]:
    workflow = yaml.safe_load(_WORKFLOW.read_text())
    entries = workflow["jobs"]["konflux-gate"]["strategy"]["matrix"]["include"]
    return {
        entry["component"]: {
            "path_prefixes": set(json.loads(entry["path_prefixes"])),
            "shared_paths": set(json.loads(entry["shared_paths"])),
        }
        for entry in entries
    }


def _pipeline_file(component: str, branch: str) -> Path:
    return _TEKTON / f"{component}-{branch}-pull-request.yaml"


def _cel(component: str, branch: str) -> str:
    pipeline = yaml.safe_load(_pipeline_file(component, branch).read_text())
    return pipeline["metadata"]["annotations"][_CEL_KEY]


def _tekton_components() -> set[str]:
    components: set[str] = set()
    for path in _TEKTON.glob("*-pull-request.yaml"):
        for branch in _BRANCHES:
            suffix = f"-{branch}-pull-request.yaml"
            if path.name.endswith(suffix):
                components.add(path.name[: -len(suffix)])
    return components


_COMPONENTS = sorted(_matrix_by_component())
_TEKTON_COMPONENTS = _tekton_components()


def test_matrix_covers_every_tekton_pull_request_pipeline() -> None:
    assert set(_COMPONENTS) == _TEKTON_COMPONENTS, (
        "konflux-gate matrix and .tekton pull-request pipelines disagree on "
        f"components: matrix {_COMPONENTS}, Tekton {sorted(_TEKTON_COMPONENTS)}"
    )


@pytest.mark.parametrize("branch", _BRANCHES)
@pytest.mark.parametrize("component", _COMPONENTS)
def test_gate_path_prefixes_match_tekton_cel(component: str, branch: str) -> None:
    matrix = _matrix_by_component()[component]
    cel = _cel(component, branch)
    starts = set(_STARTS_WITH_RE.findall(cel))
    assert starts == matrix["path_prefixes"], (
        f"{component} on {branch}: CEL prefixes {sorted(starts)} != "
        f"matrix path_prefixes {sorted(matrix['path_prefixes'])}"
    )


@pytest.mark.parametrize("branch", _BRANCHES)
@pytest.mark.parametrize("component", _COMPONENTS)
def test_gate_shared_paths_match_tekton_cel(component: str, branch: str) -> None:
    matrix = _matrix_by_component()[component]
    cel = _cel(component, branch)
    equals = set(_EQUALS_RE.findall(cel))
    assert equals == matrix["shared_paths"], (
        f"{component} on {branch}: CEL equals {sorted(equals)} != "
        f"matrix shared_paths {sorted(matrix['shared_paths'])}"
    )


@pytest.mark.parametrize("branch", _BRANCHES)
@pytest.mark.parametrize("component", _COMPONENTS)
def test_gate_watches_its_own_pipeline_file(component: str, branch: str) -> None:
    cel = _cel(component, branch)
    expected = f".tekton/{component}-{branch}-pull-request.yaml"
    assert set(_PATH_CHANGED_RE.findall(cel)) == {expected}, (
        f"{component} on {branch}: expected pathChanged on {expected}"
    )
    assert f'target_branch == "{branch}"' in cel, (
        f"{component}: CEL does not target the {branch} branch"
    )
