#!/usr/bin/env bash
# One-click macOS installer, Desktop launcher + LaunchAgent silent login auto-start, and detached launcher
# for Social Growth local Web Console (http://127.0.0.1:8787, DRAFT_ONLY = True, loopback-only).
set -euo pipefail

PORT="8787"
NO_BROWSER=0
SKIP_BOOTSTRAP=0
SKIP_AUTOSTART=0
SKIP_SHORTCUT=0
RESTART=0
CHECK_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:-8787}"
      shift 2
      ;;
    --no-browser)
      NO_BROWSER=1
      shift
      ;;
    --skip-bootstrap)
      SKIP_BOOTSTRAP=1
      shift
      ;;
    --skip-autostart)
      SKIP_AUTOSTART=1
      shift
      ;;
    --skip-shortcut)
      SKIP_SHORTCUT=1
      shift
      ;;
    --restart)
      RESTART=1
      shift
      ;;
    --check-only)
      CHECK_ONLY=1
      shift
      ;;
    *)
      shift
      ;;
  esac
done

export PATH="/opt/homebrew/bin:/usr/local/bin:${PATH}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
START_SCRIPT="${SCRIPT_DIR}/start_console.sh"
CONSOLE_URL="http://127.0.0.1:${PORT}/"
DEFAULT_GATEWAY_URL="https://www.petenna.com/sg-api"
LOG_DIR="${HOME}/Library/Logs"
LOG_FILE="${LOG_DIR}/social-growth-console.log"
PLIST_LABEL="com.petenna.social-growth"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
DESKTOP_CMD="${HOME}/Desktop/AI增长工作台.command"

chmod +x "${START_SCRIPT}" "${SCRIPT_DIR}/install_and_launch.sh" 2>/dev/null || true

find_python311() {
  local cand
  for cand in "${REPO_ROOT}/.venv/bin/python3" /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
    if [[ -n "${cand}" && -x "${cand}" ]]; then
      if "${cand}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        echo "${cand}"
        return 0
      fi
    fi
  done
  return 1
}

find_mac_browser() {
  local cand
  for cand in \
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" \
    "/Applications/Chromium.app/Contents/MacOS/Chromium"; do
    if [[ -x "${cand}" ]]; then
      echo "${cand}"
      return 0
    fi
  done
  return 1
}

is_console_ready() {
  curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/api/projects" >/dev/null 2>&1
}

stop_existing_console() {
  if command -v lsof >/dev/null 2>&1; then
    local pids
    pids="$(lsof -ti "tcp:${PORT}" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "${pids}" ]]; then
      kill ${pids} 2>/dev/null || true
      sleep 0.6
    fi
  fi
}

echo "============================================================"
echo " Social Growth One-Click Install & Launch (macOS)"
echo " RepoRoot: ${REPO_ROOT}"
echo "============================================================"

# Step 1: Bootstrap dependencies
PY_BIN="$(find_python311 || true)"
if [[ "${SKIP_BOOTSTRAP}" -eq 0 ]]; then
  if [[ -z "${PY_BIN}" && "${CHECK_ONLY}" -eq 0 ]]; then
    if command -v brew >/dev/null 2>&1; then
      echo "[INSTALL] Installing Python 3.12 via Homebrew..."
      brew install python@3.12 || true
      PY_BIN="$(find_python311 || true)"
    else
      echo "[WARN] Python 3.11+ not found and Homebrew is not installed. Please install Homebrew or Python 3.12 first." >&2
    fi
  fi

  if ! command -v ffmpeg >/dev/null 2>&1 && [[ "${CHECK_ONLY}" -eq 0 ]]; then
    if command -v brew >/dev/null 2>&1; then
      echo "[INSTALL] Installing FFmpeg via Homebrew..."
      brew install ffmpeg || true
    else
      echo "[WARN] ffmpeg not found (needed for short video synthesis)." >&2
    fi
  fi

  if [[ -z "${PY_BIN}" ]]; then
    echo "[ERROR] Python 3.11+ is required." >&2
    exit 1
  fi

  VENV_PY="${REPO_ROOT}/.venv/bin/python3"
  if [[ ! -x "${VENV_PY}" && "${CHECK_ONLY}" -eq 0 ]]; then
    echo "[INSTALL] Creating isolated virtual environment at ${REPO_ROOT}/.venv ..."
    "${PY_BIN}" -m venv "${REPO_ROOT}/.venv"
  fi
  if [[ -x "${VENV_PY}" ]]; then
    PY_BIN="${VENV_PY}"
  fi

  if ! "${PY_BIN}" -c "import playwright, edge_tts, yt_dlp, PIL" 2>/dev/null; then
    if [[ "${CHECK_ONLY}" -eq 0 ]]; then
      installed=0
      for mirror in \
        "https://pypi.tuna.tsinghua.edu.cn/simple" \
        "https://mirrors.aliyun.com/pypi/simple" \
        ""; do
        if [[ -n "${mirror}" ]]; then
          echo "[INSTALL] Installing Python packages via ${mirror} ..."
          if "${PY_BIN}" -m pip install --upgrade --timeout 60 -i "${mirror}" playwright edge-tts yt-dlp Pillow; then
            installed=1
            break
          fi
        else
          echo "[INSTALL] Installing Python packages via official PyPI ..."
          if "${PY_BIN}" -m pip install --upgrade --timeout 60 playwright edge-tts yt-dlp Pillow; then
            installed=1
            break
          fi
        fi
      done
      if [[ "${installed}" -eq 0 ]]; then
        echo "[ERROR] Failed to install required Python packages." >&2
        exit 1
      fi
    fi
  fi

  MAC_BROWSER="$(find_mac_browser || true)"
  if [[ -z "${MAC_BROWSER}" && "${CHECK_ONLY}" -eq 0 ]]; then
    echo "[INSTALL] Chrome/Edge not detected in /Applications; installing Playwright Chromium runtime..."
    "${PY_BIN}" -m playwright install chromium || true
  fi

  # Initialize .env (pre-filled with official gateway URL) and config/enabled
  if [[ ! -f "${REPO_ROOT}/.env" && -f "${REPO_ROOT}/.env.example" && "${CHECK_ONLY}" -eq 0 ]]; then
    sed "s|^SG_GATEWAY_URL=.*$|SG_GATEWAY_URL=${DEFAULT_GATEWAY_URL}|" "${REPO_ROOT}/.env.example" > "${REPO_ROOT}/.env"
    echo "[INIT] Created .env from .env.example (official gateway pre-configured)."
  fi
  if [[ ! -f "${REPO_ROOT}/config/enabled" && -f "${REPO_ROOT}/config/enabled.example" && "${CHECK_ONLY}" -eq 0 ]]; then
    mkdir -p "${REPO_ROOT}/config"
    cp "${REPO_ROOT}/config/enabled.example" "${REPO_ROOT}/config/enabled"
    echo "[INIT] Created config/enabled from config/enabled.example."
  fi
fi

if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  echo "[CHECK] Python : ${PY_BIN:-MISSING}"
  echo "[CHECK] FFmpeg : $(command -v ffmpeg || echo MISSING)"
  echo "[CHECK] Browser: $(find_mac_browser || echo MISSING)"
  exit 0
fi

# Step 2: Desktop double-click launcher (~/Desktop/AI增长工作台.command)
if [[ "${SKIP_SHORTCUT}" -eq 0 && -d "${HOME}/Desktop" ]]; then
  cat > "${DESKTOP_CMD}" <<EOF
#!/usr/bin/env bash
"${SCRIPT_DIR}/install_and_launch.sh" --port "${PORT}" --skip-bootstrap --skip-shortcut --skip-autostart
EOF
  chmod +x "${DESKTOP_CMD}"
  echo "[SHORTCUT] Desktop shortcut ready: ${DESKTOP_CMD}"
fi

# Step 3: Silent login auto-start via macOS LaunchAgent (RunAtLoad, loopback-only)
if [[ "${SKIP_AUTOSTART}" -eq 0 && "$(uname -s)" == "Darwin" ]]; then
  mkdir -p "${HOME}/Library/LaunchAgents" "${LOG_DIR}"
  cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${START_SCRIPT}</string>
    <string>${PORT}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_FILE}</string>
  <key>StandardErrorPath</key>
  <string>${LOG_FILE}</string>
</dict>
</plist>
EOF
  if command -v launchctl >/dev/null 2>&1; then
    launchctl unload "${PLIST_PATH}" >/dev/null 2>&1 || true
    launchctl load "${PLIST_PATH}" >/dev/null 2>&1 || true
  fi
  echo "[AUTOSTART] macOS LaunchAgent enabled: ${PLIST_PATH}"
fi

# Step 4: Start or restart detached background console
if [[ "${RESTART}" -eq 1 ]]; then
  stop_existing_console
fi

if ! is_console_ready; then
  mkdir -p "${LOG_DIR}" 2>/dev/null || true
  nohup /bin/bash "${START_SCRIPT}" "${PORT}" >> "${LOG_FILE}" 2>&1 < /dev/null &
  disown 2>/dev/null || true
  for _ in $(seq 1 40); do
    sleep 0.5
    if is_console_ready; then
      break
    fi
  done
fi

if ! is_console_ready; then
  echo "[ERROR] Console did not become ready on ${CONSOLE_URL} within 20 seconds. See ${LOG_FILE}" >&2
  exit 1
fi

# Step 5: Open default browser
if [[ "${NO_BROWSER}" -eq 0 ]]; then
  if command -v open >/dev/null 2>&1; then
    open "${CONSOLE_URL}" >/dev/null 2>&1 || true
  fi
fi

echo ""
echo "[READY] Social Growth Console is live at: ${CONSOLE_URL} (DRAFT_ONLY = True, loopback-only)"
echo "[READY] Desktop Shortcut : ${DESKTOP_CMD}"
echo "[READY] Login Auto-Start : ${PLIST_PATH}"
echo "[READY] Browser Extension: ${REPO_ROOT}/browser_extension"
echo "[NEXT]  Open ${CONSOLE_URL} -> follow the 2-step quick start card (paste activation token + enter brand intro)."
exit 0
