#!/usr/bin/env bash
set -euo pipefail

project_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -n "${E2E_PYTHON:-}" ]]; then
    python_executable="${E2E_PYTHON}"
elif [[ -n "${VIRTUAL_ENV:-}" && -x "${VIRTUAL_ENV}/bin/python" ]]; then
    python_executable="${VIRTUAL_ENV}/bin/python"
elif [[ -x "${project_root}/.venv/bin/python" ]]; then
    python_executable="${project_root}/.venv/bin/python"
else
    python_executable="$(command -v python3)"
fi
if [[ ! -x "${python_executable}" ]]; then
    echo "A Python environment with the project dependencies is required." >&2
    exit 1
fi
exec "${python_executable}" -I "${project_root}/scripts/isolated_e2e.py" "$@"
