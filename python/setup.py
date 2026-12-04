#!/usr/bin/env python3
"""Prepare ComfyUI, its Python environment and managed assets.

Use the sibling database as the source of version pins and configuration.
Bootstrap the checkout, persistent directories and CUDA environment before
synchronizing models and applying user settings.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Resolve workspace paths independently of the current working directory.
SELF = Path(__file__).resolve().parent
PARENT = SELF.parent.parent
COMFY = PARENT / "comfy-ui"
PY = COMFY / ".venv/bin/python"
URL = "https://github.com/Comfy-Org/ComfyUI.git"


def database() -> Path:
    """Locate the unique sibling database directory."""
    dirs = [p for p in PARENT.glob("comfy-db*") if p.is_dir()]
    if len(dirs) != 1:
        raise RuntimeError("Expected exactly one comfy-db directory")
    return dirs[0]


def run(*args, **kwargs):
    """Run a command with stringified arguments and fail on a nonzero exit."""
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def status(message: str) -> None:
    """Announce setup work before potentially slow operations."""
    print(f"[setup] {message}", flush=True)


def capture(*args) -> str:
    """Return stripped standard output from a successful command."""
    return run(*args, stdout=subprocess.PIPE, text=True).stdout.strip()


def sync(name, *args, **kwargs):
    """Invoke a catalog synchronizer using the managed Python interpreter."""
    run(PY, SELF / ("sync-" + name + ".py"), *args, **kwargs)


def cuda_versions(torch_version: str) -> tuple[str, str]:
    """Derive the wheel suffix and CUDA version from the database pin."""
    cuda = torch_version.split("+")[1]
    # Convert a wheel suffix such as cu130 into the driver version format 13.0.
    digits = cuda[2:]
    required = digits[:-1] + "." + digits[-1]
    return cuda, required


def check_driver(required: str) -> None:
    """Check driver availability and CUDA compatibility after installation."""
    try:
        info = run("nvidia-smi", stdout=subprocess.PIPE, text=True, env=dict(os.environ, LC_ALL="C")).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("Installation completed, but NVIDIA driver/GPU is unavailable (nvidia-smi failed); CUDA validation failed.") from exc
    match = re.search(r"CUDA Version: ([0-9]+\.[0-9]+)", info)
    if not match or tuple(map(int, match[1].split("."))) < tuple(map(int, required.split("."))):
        raise RuntimeError("Installation completed, but driver CUDA does not meet required CUDA " + required)


def checkout_comfy(version: str) -> None:
    """Fetch the requested release tag and check out its commit in detached HEAD."""
    tag = f"refs/tags/v{version}"
    # Validate the remote tag before changing the local checkout.
    run("git", "ls-remote", "--exit-code", URL, tag, stdout=subprocess.DEVNULL)
    if not COMFY.is_dir():
        run("git", "clone", "--no-checkout", URL, COMFY)
    run("git", "-C", COMFY, "fetch", URL, tag)
    run("git", "-C", COMFY, "checkout", "--detach", capture("git", "-C", COMFY, "rev-parse", "FETCH_HEAD^{commit}"))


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


def prepare_python(python_version: str) -> None:
    """Ensure the requested interpreter and virtual environment are available."""
    interpreter = f"python{python_version}"
    # A Python installation without ensurepip cannot bootstrap this environment.
    if not shutil.which(interpreter) or subprocess.run([interpreter, "-c", "import ensurepip"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        status(f"Installing Python {python_version} and venv support...")
        run("sudo", "apt", "update")
        run("sudo", "apt", "install", "-y", interpreter, interpreter + "-venv")
    status(f"Preparing Python {python_version} virtual environment...")
    run(interpreter, "-m", "venv", COMFY / ".venv")
    run(PY, "-c", 'import sys; assert ".".join(map(str, sys.version_info[:2])) == sys.argv[1]', python_version)
    status("Checking for pip updates...")
    run(PY, "-m", "pip", "install", "--upgrade", "pip")


def prepare_torch(tv: str, cuda: str, required: str) -> None:
    """Reuse compatible Torch packages or install the pinned CUDA build."""
    status(f"Checking installed PyTorch {tv}, TorchVision and TorchAudio (imports and compatibility)...")
    # Check imports, exact Torch/CUDA versions and companion package requirements.
    if subprocess.run([str(PY), "-c", "import sys\ntry:\n    import torch\n    import torchvision\n    import torchaudio\n    from importlib.metadata import requires\n    from pip._vendor.packaging.requirements import Requirement\n    from pip._vendor.packaging.version import Version\n    assert torch.__version__ == sys.argv[1]\n    assert torch.version.cuda == sys.argv[2]\n    for package in (\"torchvision\", \"torchaudio\"):\n        for entry in requires(package) or ():\n            req = Requirement(entry)\n            if req.name.lower() == \"torch\" and (req.marker is None or req.marker.evaluate()):\n                assert req.specifier.contains(Version(torch.__version__), prereleases=True)\nexcept Exception:\n    sys.exit(1)", tv, required]).returncode:
        packages = ["torch==" + tv, "torchvision", "torchaudio", "--index-url", "https://download.pytorch.org/whl/" + cuda]
        status("PyTorch compatibility check failed; resolving binary wheels (dry run)...")
        # Resolve binary wheels before attempting the actual installation.
        run(PY, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--only-binary=:all:", *packages)
        status("Installing PyTorch and companion packages...")
        run(PY, "-m", "pip", "install", *packages)
    else:
        status("Installed PyTorch packages are compatible.")
    # Propagate the Torch pin to subsequent pip installations in child processes.
    constraints = COMFY / ".venv/comfy-constraints.txt"
    constraints.write_text("torch==" + tv + "\n")
    os.environ["PIP_CONSTRAINT"] = str(constraints)


def install_dependencies() -> None:
    """Install project, ComfyUI, manager and supplementary runtime dependencies."""
    status("Installing ComfySync and ComfyUI dependencies...")
    run(PY, "-m", "pip", "install", "httpx", "-r", SELF.parent / "requirements.txt", "-r", COMFY / "requirements.txt")
    if (COMFY / "manager_requirements.txt").is_file():
        status("Installing ComfyUI Manager dependencies...")
        run(PY, "-m", "pip", "install", "-r", COMFY / "manager_requirements.txt")
    status("Installing supplementary runtime dependencies...")
    run(PY, "-m", "pip", "install", *"opencv-python-headless ultralytics matrix-nio imageio-ffmpeg onnxruntime-gpu PyOpenGL-accelerate scikit-image".split())


def configure_extensions() -> None:
    """Write the relative custom-node configuration and update managed extensions."""
    # ComfyUI resolves the relative custom-node path from the YAML directory.
    (COMFY / "comfy-extension-paths.yaml").write_text("managed_extensions:\n  is_default: true\n  custom_nodes: " + json.dumps("../comfy-extensions") + "\n", encoding="utf-8")
    sync("extensions", "update")


def verify_environment(tv: str, required: str) -> None:
    """Check package consistency, exact Torch versions and actual CUDA execution."""
    # Validate dependencies before testing a real GPU tensor operation.
    status("Checking installed Python dependencies...")
    run(PY, "-m", "pip", "check")
    status("Testing PyTorch CUDA execution...")
    run(PY, "-c", "import sys\nimport torch\nif torch.__version__ != sys.argv[1] or torch.version.cuda != sys.argv[2]:\n    raise SystemExit(\"Installed Torch/CUDA version mismatch\")\nif not torch.cuda.is_available():\n    raise SystemExit(\"Torch cannot access CUDA\")\ntorch.zeros(1, device=\"cuda\").add_(1)\ntorch.cuda.synchronize()", tv, required)


def main() -> None:
    """Run the setup phases in dependency order, stopping on failure."""
    # Parse help before accessing the installation or database.
    argparse.ArgumentParser(description=__doc__).parse_args()
    status("Reading database and version pins...")
    db = database()
    comfy_version, python_version, torch_version = capture(sys.executable, SELF / "sync-versions.py", "check", "--database", db / "version-db.env").splitlines()
    cuda, required = cuda_versions(torch_version)
    status(f"Checking out ComfyUI {comfy_version}...")
    checkout_comfy(comfy_version)
    status("Preparing persistent directories...")
    prepare_directories()
    status("Preparing Python environment...")
    prepare_python(python_version)
    prepare_torch(torch_version, cuda, required)
    install_dependencies()
    status("Synchronizing extensions...")
    configure_extensions()
    # Complete asset synchronization before hardware validation.
    status("Synchronizing models...")
    sync("models", "update")
    status("Applying configuration...")
    sync("config", "update", "--database", db / "config-db.json")
    # A missing driver must not prevent installation or asset synchronization.
    status(f"Checking NVIDIA driver compatibility with CUDA {required}...")
    check_driver(required)
    verify_environment(torch_version, required)
    status("Setup completed successfully.")

if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
