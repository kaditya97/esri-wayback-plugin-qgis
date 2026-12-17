"""Build the ``wayback_explorer_esri.zip`` package uploaded to plugins.qgis.org.

The QGIS plugin repository requires the archive to contain a single top-level
``wayback_explorer_esri/`` folder with ``metadata.txt``, ``__init__.py`` and
``LICENSE``, and rejects ``__pycache__`` / compiled files, so both are handled
here.

Usage (from the repository root)::

    python package.py
"""

from __future__ import annotations

import pathlib
import zipfile

PLUGIN_DIR = "wayback_explorer_esri"
OUTPUT = "wayback_explorer_esri.zip"
SKIPPED_SUFFIXES = {".pyc", ".pyo"}
REQUIRED_FILES = ("metadata.txt", "__init__.py", "LICENSE")


def build(plugin_dir: str = PLUGIN_DIR, output: str = OUTPUT) -> pathlib.Path:
    """Create the release zip and return its path."""
    root = pathlib.Path(plugin_dir)
    if not root.is_dir():
        raise SystemExit(f"Plugin folder not found: {root}")
    missing = [name for name in REQUIRED_FILES if not (root / name).is_file()]
    if missing:
        raise SystemExit(f"{root} is missing required file(s): {', '.join(missing)}")

    target = pathlib.Path(output)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in SKIPPED_SUFFIXES:
                continue
            archive.write(path, path)
    return target


if __name__ == "__main__":
    result = build()
    print(f"built {result} ({result.stat().st_size / 1024:.1f} KB)")
