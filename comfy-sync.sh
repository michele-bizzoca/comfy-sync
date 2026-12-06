#!/usr/bin/env bash
# Dispatch lifecycle and synchronization commands to their Python implementations.
set -euo pipefail

usage() {
    printf '%s\n' 'Usage: comfy-sync.sh COMMAND [ARGUMENTS...]' \
        'Commands: setup update record compile start sync-models sync-extensions sync-versions sync-config sync-tokens'
}

if [[ $# -eq 0 ]]; then
    usage
    exit 0
fi

# Restrict dispatch to known entry points rather than accepting arbitrary paths.
case "${1:-}" in
    -h|--help)
        usage
        exit 0
        ;;
    setup|update|record|compile|start|sync-models|sync-extensions|sync-versions|sync-config|sync-tokens)
        command="$1"
        shift
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

# Resolve the actual script location, including invocation through a symlink.
script_dir="$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")"
python="$script_dir/../comfy-venv/bin/python"
export PIP_CACHE_DIR="$script_dir/../comfy-cache/pip"

# Run version operations outside the managed environment they may replace.
if [[ "$command" == sync-versions || ( "$command" == setup && ! -x "$python" ) ]]; then
    python=python3
fi

# Forward every remaining argument and preserve the child process exit status.
exec "$python" "$script_dir/python/$command.py" "$@"
