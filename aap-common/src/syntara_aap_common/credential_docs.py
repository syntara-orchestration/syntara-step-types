"""Load the installed credential target documents for an AAP step."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def credential_target_docs(
    package_dir: Path, base_targets: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Return the integration, auth recipe, and indexed extra-var recipes.

    ``base_targets`` are the step's static target filenames (the integration
    type and the ``syntara.aap.auth`` recipe). The indexed
    ``extra-var-credential-<N>.yaml`` recipes (AAP-106325) carry resolved
    Secret Value credentials for extra_vars variables bound through
    ``extra_var_credentials``. Loading order does not matter — the SDK sorts
    recipes by ID when installing the credential contract — but the glob keeps
    a deterministic order for reproducible installs.
    """
    documents = [yaml.safe_load((package_dir / target).read_text()) for target in base_targets]
    documents.extend(
        yaml.safe_load(path.read_text())
        for path in sorted(package_dir.glob("extra-var-credential-*.yaml"))
    )
    return documents
