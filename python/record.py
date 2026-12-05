#!/usr/bin/env python3
"""Record installed ComfyUI assets, configuration and versions.

Capture the current installation into the sibling database, preserving
existing catalog metadata and staging each successful output before publication.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from lifecycle_report import PhaseReport

# Resolve workspace paths independently of the current working directory.
SELF = Path(__file__).resolve().parent
PARENT = SELF.parent.parent
COMFY = PARENT / "comfy-ui"
PY = PARENT / "comfy-venv/bin/python"
CATALOGS = ("extension-db.xlsx", "model-db.xlsx")
# Only these files are replaced; the token database is left untouched.
RECORD_FILES = (*CATALOGS, "config-db.json", "version-db.env")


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


def main() -> int:
    """Record independent database files and summarize outstanding work."""
    argparse.ArgumentParser(description=__doc__).parse_args()
    report = PhaseReport("record")
    db = report.attempt("Locate database", database)
    for name, filename in (("versions", "version-db.env"), ("extensions", "extension-db.xlsx"), ("models", "model-db.xlsx"), ("config", "config-db.json")):
        report.attempt(f"Record {filename}", lambda name=name, filename=filename: record_file(db, name, filename), ("Locate database",))
    return report.finish()


def record_file(db: Path, name: str, filename: str) -> None:
    """Publish only a successfully recorded file; leave failed originals untouched."""
    with tempfile.TemporaryDirectory(prefix=".record.", dir=db) as directory:
        stage = Path(directory) / filename
        if filename in CATALOGS and (db / filename).is_file():
            shutil.copyfile(db / filename, stage)
        if name == "config" and not (COMFY / "user/default/comfy.settings.json").is_file():
            raise RuntimeError("Missing ComfyUI settings")
        sync(name, "record", "--database", stage)
        os.replace(stage, db / filename)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
