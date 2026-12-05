#!/usr/bin/env python3
"""Complete link-only rows in the model and extension catalogs."""
import argparse
import subprocess
import sys
from pathlib import Path
from lifecycle_report import PhaseReport

SELF = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true',
                        help='list candidate rows without network access or writes')
    args = parser.parse_args()
    report = PhaseReport("compile")
    for name in ("extensions", "models"):
        command = [sys.executable, str(SELF / ("sync-" + name + ".py")), "compile"]
        if args.dry_run:
            command.append("--dry-run")
        report.attempt(f"Compile {name}", lambda command=command: subprocess.run(command, check=True))
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
