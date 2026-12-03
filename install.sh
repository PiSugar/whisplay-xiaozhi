#!/bin/bash
# Install system dependencies and Python virtual environment for whisplay-xiaozhi.

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Function to check if a command exists
command_exists() {
    command -v "$1" >/dev/null 2>&1
}

is_luckfox_board() {
    [ -r /proc/device-tree/model ] || return 1
    tr -d '\0' </proc/device-tree/model | grep -qi "Luckfox Lyra Zero W"
}

download_file() {
    local url="$1"
    local output="$2"
    python3 - "$url" "$output" <<'PY'
import sys
import urllib.request

url, output = sys.argv[1], sys.argv[2]
request = urllib.request.Request(url, headers={"User-Agent": "whisplay-xiaozhi/1.0"})
with urllib.request.urlopen(request, timeout=120) as response:
    data = response.read()
if not data:
    raise SystemExit(f"empty download from {url}")
with open(output, "wb") as handle:
    handle.write(data)
print(f"downloaded {output} ({len(data)} bytes)")
PY
}

pip_install() {
    if ! pip install "${PIP_RESUME_ARGS[@]}" --retries 10 --timeout 120 "$@"; then
        echo "pip install failed, retrying without the local cache..."
        pip install "${PIP_RESUME_ARGS[@]}" --no-cache-dir --retries 10 --timeout 120 "$@"
    fi
}

install_luckfox() {
    echo "=== Luckfox Lyra Zero W detected ==="
    echo "Model: $(tr -d '\0' </proc/device-tree/model)"
    if [ "$(id -u)" -ne 0 ]; then
        echo "Warning: run this script as root so the daemon and ALSA devices are usable."
    fi

    local missing=0
    for cmd in python3 sox ffmpeg unzip; do
        if ! command_exists "$cmd"; then
            echo "Missing required command: $cmd"
            missing=1
        fi
    done
    [ "$missing" -eq 0 ] || exit 1

    echo "=== Creating Python virtual environment ==="
    if [ ! -x venv/bin/python ]; then
        python3 -m venv --system-site-packages venv
    fi
    source venv/bin/activate

    # Slow or lossy Wi-Fi links can truncate the large armv7 wheels. pip 24.1+
    # can resume a partial download; upgrade the bundled pip when possible.
    python -m pip install --upgrade pip --retries 10 --timeout 120 >/dev/null 2>&1 || true
    PIP_RESUME_ARGS=()
    if pip install --help 2>/dev/null | grep -q -- "--resume-retries"; then
        PIP_RESUME_ARGS=(--resume-retries 10)
    fi

    echo "=== Installing Python packages ==="
    # PyPI does not publish armv7 wheels for numpy/cryptography; piwheels does.
    # cairosvg is intentionally skipped: this image has no libcairo, and the UI
    # falls back to text-only emoji rendering when it is unavailable.
    pip_install --extra-index-url https://www.piwheels.org/simple --prefer-binary \
        "numpy>=1.24" "websockets>=12.0" "opuslib>=3.0.1" \
        "python-dotenv>=1.0" "requests>=2.31" "PySocks>=1.7" \
        "paho-mqtt>=1.6" "cryptography>=41.0" "spidev>=3.6"

    if ! python -c "import gpiod" >/dev/null 2>&1; then
        echo "=== Installing dependency-free gpiod for standalone mode ==="
        if [ -d /opt/whisplay/runtime/gpiod ]; then
            local site_packages
            site_packages=$(python -c 'import site; print(site.getsitepackages()[0])')
            cp -r /opt/whisplay/runtime/gpiod "$site_packages/"
        else
            echo "gpiod not available; daemon mode still works and standalone mode is disabled."
        fi
    fi

    echo "=== Installing native BLAS and Opus libraries ==="
    python tools/install-luckfox-runtime.py --venv "$SCRIPT_DIR/venv"

    echo "=== Downloading fonts ==="
    mkdir -p assets
    if [ ! -s assets/NotoSansSC-Bold.ttf ]; then
        download_file \
            "https://storage.whisplay.ai/whisplay-ai-chatbot/NotoSansSC-Bold.ttf" \
            "assets/NotoSansSC-Bold.ttf"
    else
        echo "assets/NotoSansSC-Bold.ttf already exists, skipping."
    fi

    case "$(uname -m)" in
        aarch64|arm64) WATERCOLOR_ARCH_DIR="linux-aarch64" ;;
        armv7l|armv7) WATERCOLOR_ARCH_DIR="linux-armv7l" ;;
        *)
            echo "Unsupported Luckfox architecture: $(uname -m)" >&2
            exit 1
            ;;
    esac
    if [ -f "rust/watercolor_renderer/prebuilt/$WATERCOLOR_ARCH_DIR/_watercolor_rust.so" ]; then
        cp "rust/watercolor_renderer/prebuilt/$WATERCOLOR_ARCH_DIR/_watercolor_rust.so" \
            display/_watercolor_rust.so
        echo "Installed prebuilt Rust renderer for $(uname -m)"
    else
        echo "No prebuilt Rust renderer for $(uname -m); the classic UI works without it."
    fi

    echo "=== Creating .env from template ==="
    if [ ! -f .env ]; then
        cp .env.template .env
        echo "Created .env from template"
    else
        echo ".env already exists, skipping"
    fi

    register_daemon_app

    echo "=== Done ==="
    echo "Launch xiaozhi from the Whisplay daemon app list, or run: bash run.sh"
    echo "On first boot, the LCD will show a verification code — enter it on xiaozhi.me to pair."
}

register_daemon_app() {
    local socket_path="/tmp/whisplay-daemon.sock"
    local app_id="whisplay-xiaozhi"

    if [ ! -S "$socket_path" ]; then
        echo "whisplay-daemon socket not found, skip daemon app registration."
        return
    fi

    echo "=== Registering app to whisplay-daemon ==="
    python3 - <<EOF
import json
import socket

socket_path = "$socket_path"
payload = {
    "version": 1,
    "cmd": "app.register",
    "payload": {
        "app_id": "$app_id",
        "display_name": "xiaozhi",
        "icon": "AI",
        "launch_command": "bash $SCRIPT_DIR/run.sh",
        "cwd": "$SCRIPT_DIR",
        "persist": True,
    },
}

try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(socket_path)
        client.sendall((json.dumps(payload) + "\\n").encode("utf-8"))
        line = client.makefile("r").readline().strip()
    if not line:
        raise RuntimeError("empty response from whisplay-daemon")
    resp = json.loads(line)
    if resp.get("ok"):
        print("whisplay-daemon app.register success")
    else:
        print("whisplay-daemon app.register failed:", resp.get("error", "unknown"))
except Exception as e:
    print("whisplay-daemon app.register error:", e)
EOF
}

if is_luckfox_board; then
    install_luckfox
    exit 0
fi

echo "=== Installing system dependencies ==="
sudo apt-get update
sudo apt-get install -y \
    python3 python3-venv python3-pip \
    python3-lgpio \
    sox libsox-fmt-all ffmpeg \
    libopus0 libopus-dev \
    libcairo2-dev libgirepository1.0-dev \
    cargo rustc \
    unzip

PLUS_DETECTED=false
VENV_PYTHON=python3
VENV_OPTIONS=()
if python3 -m hardware.whisplay_model >/dev/null; then
    PLUS_DETECTED=true
    echo "=== Installing Whisplay Plus desktop dependencies ==="
    sudo apt-get install -y python3-gi gir1.2-gtk-4.0 fonts-noto-cjk fonts-noto-color-emoji wlr-randr
    VENV_PYTHON=/usr/bin/python3
    VENV_OPTIONS+=(--system-site-packages)
fi
echo "=== Creating Python virtual environment ==="
"$VENV_PYTHON" -m venv "${VENV_OPTIONS[@]}" venv
source venv/bin/activate

echo "=== Installing Python packages ==="
pip install --upgrade pip
pip install -r requirements.txt
pip install gpiod

echo "=== Preparing required Rust watercolor renderer ==="
case "$(uname -m)" in
    aarch64|arm64) WATERCOLOR_ARCH_DIR="linux-aarch64" ;;
    armv7l|armv7) WATERCOLOR_ARCH_DIR="linux-armv7l" ;;
    armv6l|armv6) WATERCOLOR_ARCH_DIR="linux-armv6l" ;;
    *)
        echo "Unsupported Raspberry Pi architecture: $(uname -m)" >&2
        exit 1
        ;;
esac
WATERCOLOR_PREBUILT="rust/watercolor_renderer/prebuilt/$WATERCOLOR_ARCH_DIR/_watercolor_rust.so"
if [ -f "$WATERCOLOR_PREBUILT" ]; then
    cp "$WATERCOLOR_PREBUILT" display/_watercolor_rust.so
    echo "Installed prebuilt Rust renderer for $(uname -m)"
else
    bash tools/build_watercolor_rust.sh
fi

echo "=== Ensuring gpiod runtime is available ==="
if ! python3 -c "import gpiod" >/dev/null 2>&1; then
    echo "System python missing gpiod, trying apt package..."
    sudo apt-get install -y python3-gpiod || true
fi

# openwakeword is optional
pip install openwakeword 2>/dev/null || echo "openwakeword install failed (optional)"

echo "=== Downloading fonts and emojis ==="
cd "$SCRIPT_DIR/assets"
if command_exists wget; then
    wget -O NotoSansSC-Bold.ttf https://storage.whisplay.ai/whisplay-ai-chatbot/NotoSansSC-Bold.ttf

    if [ ! -f "emoji_svg.zip" ]; then
        wget -O emoji_svg.zip https://storage.whisplay.ai/whisplay-ai-chatbot/emoji_svg.zip
    else
        echo "emoji_svg.zip already exists, skip download."
    fi
elif command_exists curl; then
    curl -fL -o NotoSansSC-Bold.ttf https://storage.whisplay.ai/whisplay-ai-chatbot/NotoSansSC-Bold.ttf

    if [ ! -f "emoji_svg.zip" ]; then
        curl -fL -o emoji_svg.zip https://storage.whisplay.ai/whisplay-ai-chatbot/emoji_svg.zip
    else
        echo "emoji_svg.zip already exists, skip download."
    fi
else
    echo "Neither wget nor curl is installed."
    exit 1
fi

if [ ! -s "NotoSansSC-Bold.ttf" ]; then
    echo "Error: required font NotoSansSC-Bold.ttf is missing or empty."
    exit 1
fi
# overwrite if exists
unzip -o emoji_svg.zip
cd "$SCRIPT_DIR"

echo "=== Creating .env from template ==="
if [ ! -f .env ]; then
    cp .env.template .env
    echo "Created .env from template"
else
    echo ".env already exists, skipping"
fi

if [ "$PLUS_DETECTED" = true ]; then
    python3 tools/install-plus-shortcut.py
else
    register_daemon_app
fi

echo "=== Done ==="
if [ "$PLUS_DETECTED" = true ]; then
    echo "Open Whisplay XiaoZhi from the desktop, or run bash run.sh in a desktop terminal."
else
    echo "Run: bash run.sh"
fi
echo "On first boot, the LCD will show a verification code — enter it on xiaozhi.me to pair."
