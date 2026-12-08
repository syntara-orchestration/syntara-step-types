"""Run the AAP Job step with the SDK runtime server."""

from __future__ import annotations

from syntara_plugin.runtime.server import main as serve_sdk_runtime


def main() -> None:
    """Serve the resolved compiled revision over the EP-authenticated channel."""
    serve_sdk_runtime()


if __name__ == "__main__":
    main()
