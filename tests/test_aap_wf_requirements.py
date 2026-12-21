"""The aap-wf image lock must stay an export of uv.lock."""

from __future__ import annotations

import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_REQUIREMENTS = _REPO / "aap-wf" / "requirements-konflux.txt"


def test_aap_wf_requirements_match_lock() -> None:
    exported = subprocess.check_output(
        [
            "uv",
            "export",
            "--frozen",
            "--offline",
            "--package",
            "syntara-node-aap-wf",
            "--no-dev",
            "--no-emit-workspace",
        ],
        cwd=_REPO,
        text=True,
    )

    def _pins(text: str) -> str:
        return "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        ).strip()

    assert _pins(exported) == _pins(_REQUIREMENTS.read_text(encoding="utf-8"))
