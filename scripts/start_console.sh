#!/usr/bin/env bash
# macOS / Unix launcher for Social Growth local Web Console (loopback-only 127.0.0.1, DRAFT_ONLY = True)
set -euo pipefail

PORT="${1:-8787}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

# Ensure Homebrew paths are available even when launched from macOS LaunchAgent / Finder
export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH}"

# Silently load .env without echoing secrets
ENV_FILE="${REPO_ROOT}/.env"
if [[ -f "${ENV_FILE}" ]]; then
  while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
    line="${raw_line#"${raw_line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    if [[ "${line}" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      key="${BASH_REMATCH[1]}"
      val="${BASH_REMATCH[2]}"
      val="${val#"${val%%[![:space:]]*}"}"
      val="${val%"${val##*[![:space:]]}"}"
      if [[ "${val}" == \"*\" && "${val}" == *\" ]]; then
        val="${val:1:${#val}-2}"
      elif [[ "${val}" == \'*\' && "${val}" == *\' ]]; then
        val="${val:1:${#val}-2}"
      fi
      export "${key}=${val}"
    fi
  done < "${ENV_FILE}"
fi

# Resolve Python interpreter (prefer project .venv)
PY_BIN=""
if [[ -x "${REPO_ROOT}/.venv/bin/python3" ]]; then
  PY_BIN="${REPO_ROOT}/.venv/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  PY_BIN="$(command -v python3)"
else
  echo "[ERROR] python3 not found. Please run scripts/install_and_launch.sh first." >&2
  exit 1
fi

# Idempotent guard: exit cleanly if loopback port is already responding
if curl -fsS --max-time 1 "http://127.0.0.1:${PORT}/api/projects" >/dev/null 2>&1; then
  echo "[SG-16] Local Web Console is already running on http://127.0.0.1:${PORT}"
  exit 0
fi

echo "[SG-16] Starting Social Growth local Web Console on http://127.0.0.1:${PORT}"
exec "${PY_BIN}" "${REPO_ROOT}/scripts/web_console.py" --host 127.0.0.1 --port "${PORT}"
