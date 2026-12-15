# Comfy Sync

**Reproducible ComfyUI environments**

A command-line toolkit for setting up, synchronizing, and recording a ComfyUI installation. Keep an inventory of your models, extensions, settings, variables and runtime versions in a separate inventory, then rebuild your environment anytime and anywhere.

## Installation

Clone this repository into your workspace, alongside your `comfy-db*` directory:

```bash
git clone https://github.com/michele-bizzoca/comfy-sync.git
cd comfy-sync
```

The inventory supplies the runtime versions, model and extension catalogs, and settings. See the [technical guide](docs/technical-guide.md#database-reference) for the file formats.

## Requirements

- Linux with an NVIDIA GPU and a compatible driver. Automated setup targets Debian and Ubuntu.
- Bash, Git, Python 3 with `venv`, network access, and sufficient storage.
- A valid inventory. Automatic discovery expects exactly one sibling directory matching `comfy-db*`.

## Quick start

Once the inventory is ready, provision and start ComfyUI:

```bash
./comfy-sync.sh setup
./comfy-sync.sh start --listen 127.0.0.1
```

## Commands

| Command | Purpose |
|---|---|
| `setup` | Set up the pinned runtime, then synchronize models, extensions, and settings. |
| `update` | Reconcile an existing installation and report runtime version mismatches. |
| `record` | Capture the installed inventory, settings, and runtime versions. |
| `compile` | Fill missing metadata in link-only model and extension catalog rows. |
| `start` | Launch ComfyUI and forward any additional launch options. |

## Synchronizers

| Command | Inventory | Purpose |
|---|---|---|
| `sync-models` | `model-db.xlsx` | Download and verify model files. |
| `sync-extensions` | `extension-db.xlsx` | Synchronize Git extensions, optionally pinned to commits. |
| `sync-versions` | `version-db.env` | Check, install, or record runtime versions. |
| `sync-config` | `config-db.json` | Synchronize native ComfyUI settings. |
| `sync-tokens` | `token-db.env` | Validate local environment assignments. |

## Verification and safety

```bash
./comfy-sync.sh sync-models update --dry-run
./comfy-sync.sh sync-extensions update --dry-run
./comfy-sync.sh sync-models verify --only-models
```

Update and remove can delete files or repositories not listed in the desired inventory. Use dedicated managed directories and review dry runs before making changes. Model verification checks SHA-256 by default; `--skip-sha` is faster but cannot detect same-size corruption. Keep real tokens out of Git.

## Documentation

The [technical guide](docs/technical-guide.md) covers the workspace layout, catalog schemas, command options, and recovery limitations.

## License

[MIT](LICENSE)
