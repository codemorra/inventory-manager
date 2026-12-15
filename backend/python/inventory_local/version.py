"""Application version from the root ``package.json``, the source of the generated ``APP_VERSION``."""

import json
import sys
from pathlib import Path


def application_version() -> str:
    """Read the version the backend was built with.

    Source runs read the repository's root ``package.json``. Frozen packages read the
    ``app-version.json`` copy written at build time, so they keep their build version.

    Raises:
        OSError: The version source is missing.
        ValueError: The version source defines no version.
    """
    here = Path(__file__).resolve()
    source = here.parent / "app-version.json" if getattr(sys, "frozen", False) else here.parents[3] / "package.json"
    document = json.loads(source.read_text(encoding="utf-8"))
    version = document.get("version") if isinstance(document, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError("The root package.json must define an application version.")
    return version
