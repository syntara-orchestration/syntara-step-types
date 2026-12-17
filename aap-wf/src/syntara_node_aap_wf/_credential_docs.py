"""Load the installed credential target documents for the AAP workflow job step."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_BASE_TARGETS = ("integration.yaml", "aap-credential.yaml")


def credential_target_docs(package_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return the integration, auth recipe, and indexed extra-var recipes.

    The indexed ``extra-var-credential-<N>.yaml`` recipes (AAP-106325) carry
    resolved Secret Value credentials for extra_vars variables bound through
    ``extra_var_credentials``. Loading order does not matter — the SDK sorts
    recipes by ID when installing the credential contract — but the glob keeps
    a deterministic order for reproducible installs.
    """
    directory = package_dir or Path(__file__).parent
    documents = [
        yaml.safe_load((directory / target).read_text()) for target in _BASE_TARGETS
    ]
    documents.extend(
        yaml.safe_load(path.read_text())
        for path in sorted(directory.glob("extra-var-credential-*.yaml"))
    )
    return documents
