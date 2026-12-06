#!/usr/bin/env python3
"""Prepare ComfyUI, its Python environment and managed assets.

Use the sibling database as the source of version pins and configuration.
Bootstrap the checkout, persistent directories and CUDA environment before
synchronizing models and applying user settings.
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from lifecycle_report import PhaseReport
from runtime_install import COMFY, PARENT, PY, SELF, capture, run, update_runtime

def database() -> Path:
    """Locate the unique sibling database directory."""
    dirs = [p for p in PARENT.glob("comfy-db*") if p.is_dir()]
    if len(dirs) != 1:
        raise RuntimeError("Expected exactly one comfy-db directory")
    return dirs[0]


def sync(name, *args, **kwargs):
    """Invoke a catalog synchronizer using the managed Python interpreter."""
    run(PY, SELF / ("sync-" + name + ".py"), *args, **kwargs)


def prepare_directories() -> None:
    """Move initial assets to persistent sibling directories without replacing existing destinations."""
    for source, dest in (("models", "models"), ("output", "output"), ("input", "input"), ("custom_nodes", "extensions")):
        src, dst = COMFY / source, PARENT / ("comfy-" + dest)
        # Migrate only when the destination does not already exist.
        if src.is_dir() and not dst.exists() and not dst.is_symlink():
            shutil.move(str(src), str(dst))
        dst.mkdir(parents=True, exist_ok=True)
    # ComfyUI still scans its built-in custom_nodes directory.
    (COMFY / "custom_nodes").mkdir(parents=True, exist_ok=True)
    (COMFY / "user/default").mkdir(parents=True, exist_ok=True)


def configure_extensions() -> None:
    """Write the relative custom-node configuration and update managed extensions."""
    # ComfyUI resolves the relative custom-node path from the YAML directory.
    (COMFY / "comfy-extension-paths.yaml").write_text("managed_extensions:\n  is_default: true\n  custom_nodes: " + json.dumps("../comfy-extensions") + "\n", encoding="utf-8")
    sync("extensions", "update")


def main() -> int:
    """Attempt independent setup phases and report failures and prerequisites."""
    argparse.ArgumentParser(description=__doc__).parse_args()
    report = PhaseReport("setup")
    db = report.attempt("Locate database", database)

    def read_pins():
        return capture(sys.executable, SELF / "sync-versions.py", "check", "--database", db / "version-db.env").splitlines()

    update_runtime(report, read_pins, ("Locate database",))
    report.attempt("Prepare persistent directories", prepare_directories, ("Checkout ComfyUI",))
    report.attempt("Synchronize extensions", configure_extensions, ("Install dependencies", "Prepare persistent directories"))
    # Asset synchronization does not require a successful GPU check or Torch import.
    report.attempt("Synchronize models", lambda: sync("models", "update"), ("Prepare Python", "Prepare persistent directories", "Locate database"))
    report.attempt("Apply configuration", lambda: sync("config", "update", "--database", db / "config-db.json"), ("Prepare Python", "Prepare persistent directories", "Locate database"))
    return report.finish()

if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
