"""Report lifecycle phases without hiding incomplete work."""
import subprocess
import sys


class PhaseReport:
    def __init__(self, name):
        self.name = name
        self.results = {}

    def attempt(self, label, action, requires=()):
        missing = [item for item in requires if self.results.get(item, ("", ""))[0] != "OK"]
        if missing:
            self.results[label] = ("SKIPPED", "requires " + ", ".join(missing))
            return None
        print(f"[{self.name}] {label}...", flush=True)
        try:
            value = action()
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            # Child commands already print detailed errors; avoid echoing command arguments.
            detail = f"exit code {exc.returncode}" if isinstance(exc, subprocess.CalledProcessError) else str(exc)
            self.results[label] = ("FAILED", detail)
            print(f"[{self.name}] {label} failed: {detail}", file=sys.stderr, flush=True)
            return None
        self.results[label] = ("OK", "")
        return value

    def finish(self):
        print(f"\n[{self.name}] Final report", flush=True)
        for label, (state, detail) in self.results.items():
            print(f"  {state}: {label}" + (f" — {detail}" if detail else ""), flush=True)
        outstanding = [label for label, (state, _) in self.results.items() if state != "OK"]
        print("Remaining work: " + (", ".join(outstanding) if outstanding else "none"), flush=True)
        return int(bool(outstanding))
