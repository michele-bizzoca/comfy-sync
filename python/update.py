#!/usr/bin/env python3
"""Synchronize managed assets and verify installed versions.

Update extensions, models and user settings independently. Report version
mismatches without automatically upgrading ComfyUI, Python or Torch.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path
from lifecycle_report import PhaseReport

# Resolve workspace paths independently of the current working directory.
SELF = Path(__file__).resolve().parent
PARENT = SELF.parent.parent
COMFY = PARENT / "comfy-ui"
PY = PARENT / "comfy-venv/bin/python"


def database() -> Path:
    """Locate the unique sibling database directory."""
    dirs = [p for p in PARENT.glob("comfy-db*") if p.is_dir()]
    if len(dirs) != 1:
        raise RuntimeError("Expected exactly one comfy-db directory")
    return dirs[0]


def run(*args, **kwargs):
    """Run a command with stringified arguments and fail on a nonzero exit."""
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def sync(name, *args, **kwargs):
    """Invoke a catalog synchronizer using the managed Python interpreter."""
    run(PY, SELF / ("sync-" + name + ".py"), *args, **kwargs)


def update_extensions() -> None:
    """Update extensions while preserving the Torch constraint established by setup."""
    # Require the setup-generated pin before installing extension dependencies.
    constraints = PARENT / "comfy-venv/comfy-constraints.txt"
    if not constraints.is_file():
        raise RuntimeError("Missing pip constraints; run setup first")
    sync("extensions", "update", env=dict(os.environ, PIP_CONSTRAINT=str(constraints)))


def main() -> int:
    """Attempt all independent update phases and summarize remaining work."""
    argparse.ArgumentParser(description=__doc__).parse_args()
    os.environ["PIP_CACHE_DIR"] = str(PARENT / "comfy-cache/pip")
    report = PhaseReport("update")
    db = report.attempt("Locate database", database)
    report.attempt("Extension sync", update_extensions, ("Locate database",))
    report.attempt("Model sync", lambda: sync("models", "update"), ("Locate database",))
    report.attempt("Configuration sync", lambda: sync("config", "update", "--database", db / "config-db.json"), ("Locate database",))
    report.attempt("Version verification (no automatic upgrade)", lambda: sync("versions", "verify", "--database", db / "version-db.env"), ("Locate database",))
    return report.finish()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
