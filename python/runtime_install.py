"""Shared installer for the pinned ComfyUI runtime."""

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

SELF = Path(__file__).resolve().parent
PARENT = SELF.parent.parent
COMFY = PARENT / "comfy-ui"
VENV = PARENT / "comfy-venv"
PY = VENV / "bin/python"
URL = "https://github.com/Comfy-Org/ComfyUI.git"


def run(*args, **kwargs):
    return subprocess.run([str(arg) for arg in args], check=True, **kwargs)


def status(message: str) -> None:
    print(f"[runtime] {message}", flush=True)


def capture(*args) -> str:
    return run(*args, stdout=subprocess.PIPE, text=True).stdout.strip()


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
    run("git", "-C", COMFY, "fetch", URL, f"{tag}:{tag}")
    target = capture("git", "-C", COMFY, "rev-parse", f"{tag}^{{commit}}")
    current = subprocess.run(
        ["git", "-C", str(COMFY), "rev-parse", "--verify", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    if current.stdout.strip() != target:
        run("git", "-C", COMFY, "checkout", "--detach", target)


def prepare_python(python_version: str) -> None:
    """Ensure the requested interpreter and virtual environment are available."""
    version_probe = 'import sys; print(".".join(map(str, sys.version_info[:2])))'
    current = subprocess.run(
        [str(PY), "-c", version_probe], capture_output=True, text=True, check=False,
    ) if PY.is_file() else None
    if current is not None and current.returncode == 0 and current.stdout.strip() == python_version:
        status(f"Reusing the Python {python_version} virtual environment.")
        return

    interpreter = f"python{python_version}"
    # A Python installation without ensurepip cannot bootstrap this environment.
    if not shutil.which(interpreter) or subprocess.run([interpreter, "-c", "import ensurepip"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        status(f"Installing Python {python_version} and venv support...")
        run("sudo", "apt", "update")
        run("sudo", "apt", "install", "-y", interpreter, interpreter + "-venv")
    status(f"Preparing Python {python_version} virtual environment...")
    backup = None
    if VENV.exists():
        backup_dir = Path(tempfile.mkdtemp(prefix=VENV.name + ".previous-", dir=VENV.parent))
        backup = backup_dir / VENV.name
        VENV.rename(backup)
    try:
        run(interpreter, "-m", "venv", VENV)
        if capture(PY, "-c", version_probe) != python_version:
            raise RuntimeError(f"Virtual environment did not use Python {python_version}")
        run(PY, "-m", "pip", "install", "--upgrade", "pip")
    except (OSError, RuntimeError, subprocess.CalledProcessError):
        if VENV.exists():
            shutil.rmtree(VENV)
        if backup is not None:
            backup.rename(VENV)
            backup.parent.rmdir()
        raise
    if backup is not None:
        status(f"Previous virtual environment retained at {backup}.")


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
    constraints = PARENT / "comfy-venv/comfy-constraints.txt"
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


def verify_environment(tv: str, required: str) -> None:
    """Check exact Torch versions and actual CUDA execution."""
    status("Testing PyTorch CUDA execution...")
    run(PY, "-c", "import sys\nimport torch\nif torch.__version__ != sys.argv[1] or torch.version.cuda != sys.argv[2]:\n    raise SystemExit(\"Installed Torch/CUDA version mismatch\")\nif not torch.cuda.is_available():\n    raise SystemExit(\"Torch cannot access CUDA\")\ntorch.zeros(1, device=\"cuda\").add_(1)\ntorch.cuda.synchronize()", tv, required)


def update_runtime(report, read_pins, prerequisites=()):
    """Apply the core pins and register the same phases for both CLI entry points."""
    os.environ["PIP_CACHE_DIR"] = str(PARENT / "comfy-cache/pip")

    def read_versions():
        comfy, python, torch = read_pins()
        return comfy, python, torch, *cuda_versions(torch)

    # A previous runtime pin must not constrain resolution of the new Torch wheel.
    constraints = VENV / "comfy-constraints.txt"
    if os.environ.get("PIP_CONSTRAINT") == str(constraints):
        del os.environ["PIP_CONSTRAINT"]
    pins = report.attempt("Read version pins", read_versions, prerequisites)
    report.attempt("Checkout ComfyUI", lambda: checkout_comfy(pins[0]), ("Read version pins",))
    report.attempt("Prepare Python", lambda: prepare_python(pins[1]), ("Checkout ComfyUI",))
    report.attempt("Prepare PyTorch", lambda: prepare_torch(*pins[2:]), ("Prepare Python",))
    report.attempt("Install dependencies", install_dependencies, ("Prepare PyTorch",))
    report.attempt("Check NVIDIA driver", lambda: check_driver(pins[4]), ("Read version pins",))
    report.attempt("Check Python dependencies", lambda: run(PY, "-m", "pip", "check"), ("Install dependencies",))
    report.attempt("Test CUDA execution", lambda: verify_environment(pins[2], pins[4]), ("Install dependencies", "Check NVIDIA driver"))
