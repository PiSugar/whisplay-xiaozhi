import os
from dotenv import load_dotenv

load_dotenv()

# Application version
APP_VERSION = "1.5.5"


def _detect_luckfox() -> bool:
    """True on the Luckfox Lyra Zero W buildroot image."""
    try:
        with open("/proc/device-tree/model", "rb") as handle:
            if b"luckfox lyra zero w" in handle.read().lower():
                return True
    except OSError:
        pass
    try:
        with open("/proc/device-tree/compatible", "rb") as handle:
            return b"luckfox,lyra-zero-w" in handle.read().lower()
    except OSError:
        return False


IS_LUCKFOX = _detect_luckfox()


def _get(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _bool(key: str, default: str = "false") -> bool:
    return _get(key, default).lower() in ("true", "1", "yes")


def _int(key: str, default: str = "0") -> int:
    try:
        return int(_get(key, default))
    except ValueError:
        return int(default)


def _float(key: str, default: str = "0.0") -> float:
    try:
        return float(_get(key, default))
    except ValueError:
        return float(default)


def _csv(key: str, default: str = "") -> str:
    return ",".join(item.strip() for item in _get(key, default).split(",") if item.strip())


# XiaoZhi server
OTA_URL = _get("XIAOZHI_OTA_URL", "https://api.tenclass.net/xiaozhi/ota/")
DEVICE_ID = _get("XIAOZHI_DEVICE_ID")
CLIENT_ID = _get("XIAOZHI_CLIENT_ID")

# Direct WebSocket connection (bypasses OTA activation entirely)
# Set both to connect directly to a self-hosted xiaozhi-esp32-server.
WS_URL = _get("XIAOZHI_WS_URL")    # e.g., ws://192.168.1.100:8000/xiaozhi/v1/
WS_TOKEN = _get("XIAOZHI_WS_TOKEN")  # auth token (empty string if auth disabled)

# Audio
ALSA_INPUT_DEVICE = _get("ALSA_INPUT_DEVICE", "default")
ALSA_OUTPUT_DEVICE = _get("ALSA_OUTPUT_DEVICE", "default")
AUDIO_INPUT_SAMPLE_RATE = _int("AUDIO_INPUT_SAMPLE_RATE", "16000")
AUDIO_OUTPUT_SAMPLE_RATE = _int("AUDIO_OUTPUT_SAMPLE_RATE", "24000")
AUDIO_OUTPUT_TAIL_PADDING_MS = _int("AUDIO_OUTPUT_TAIL_PADDING_MS", "120")
AUDIO_OUTPUT_DRAIN_TIMEOUT_SEC = _float("AUDIO_OUTPUT_DRAIN_TIMEOUT_SEC", "4")

# Voice barge-in while assistant TTS is playing. Disabled by default because
# acoustic echo varies between enclosures; tune the RMS threshold if enabled.
BARGE_IN_ENABLED = _bool("BARGE_IN_ENABLED", "false")
BARGE_IN_MIN_RMS = max(100, _int("BARGE_IN_MIN_RMS", "850"))
BARGE_IN_REQUIRED_FRAMES = max(1, min(10, _int("BARGE_IN_REQUIRED_FRAMES", "4")))
BARGE_IN_WARMUP_MS = max(0, min(2000, _int("BARGE_IN_WARMUP_MS", "350")))

# Wake word
WAKE_WORD_ENABLED = _bool("WAKE_WORD_ENABLED", "false")
WAKE_WORDS = [w.strip() for w in _get("WAKE_WORDS", "hey_jarvis").split(",") if w.strip()]
WAKE_WORD_THRESHOLD = _float("WAKE_WORD_THRESHOLD", "0.5")
WAKE_WORD_COOLDOWN_SEC = _float("WAKE_WORD_COOLDOWN_SEC", "1.5")

# Display
LCD_BRIGHTNESS = _int("LCD_BRIGHTNESS", "100")
FONT_PATH = _get("FONT_PATH")
DISPLAY_SCROLL_SPEED = _float("DISPLAY_SCROLL_SPEED", "1.0")
DISPLAY_UI_STYLE = _get("DISPLAY_UI_STYLE", "classic").lower()
if DISPLAY_UI_STYLE not in ("classic", "watercolor", "robot"):
    DISPLAY_UI_STYLE = "classic"
ROBOT_FPS = max(1, min(60, _int("ROBOT_FPS", "30")))
ROBOT_SLEEP_AFTER = max(5.0, _float("ROBOT_SLEEP_AFTER", "45"))
ROBOT_EVENTS_ENABLED = _bool("ROBOT_EVENTS_ENABLED", "true")
WATERCOLOR_FPS = max(1, min(20, _int("WATERCOLOR_FPS", "8")))
WATERCOLOR_DIAMETER = max(100, min(220, _int("WATERCOLOR_DIAMETER", "168")))
WATERCOLOR_RENDER_SCALE = max(
    0.2, min(1.0, _float("WATERCOLOR_RENDER_SCALE", "0.37"))
)
WATERCOLOR_SMOOTH_FBM = _bool("WATERCOLOR_SMOOTH_FBM", "false")
WATERCOLOR_TEMPORAL_3D = _bool("WATERCOLOR_TEMPORAL_3D", "false")
WATERCOLOR_AUDIO_REACTIVITY = max(
    0.5, min(5.0, _float("WATERCOLOR_AUDIO_REACTIVITY", "3.6"))
)
WATERCOLOR_SPEECH_MOTION = max(
    0.5, min(5.0, _float("WATERCOLOR_SPEECH_MOTION", "4.5"))
)
WATERCOLOR_THREADS = max(1, min(4, _int("WATERCOLOR_THREADS", "2")))
WATERCOLOR_CAPTION_PAGE_SECONDS = max(
    0.5, min(10.0, _float("WATERCOLOR_CAPTION_PAGE_SECONDS", "3.0"))
)
WATERCOLOR_CAPTION_FONT_SIZE = max(
    10, min(24, _int("WATERCOLOR_CAPTION_FONT_SIZE", "15"))
)
WATERCOLOR_CAPTION_OFFSET_X = max(
    -20, min(20, _int("WATERCOLOR_CAPTION_OFFSET_X", "3"))
)

# Battery
PISUGAR_ENABLED = _bool("PISUGAR_ENABLED", "true")
PISUGAR_HOST = _get("PISUGAR_HOST", "127.0.0.1")
PISUGAR_PORT = _int("PISUGAR_PORT", "8423")
BATTERY_POLL_INTERVAL = _int("BATTERY_POLL_INTERVAL", "5")

# MCP local command tool
LOCAL_COMMAND_TOOL_ENABLED = _bool("XIAOZHI_LOCAL_COMMAND_TOOL_ENABLED", "true")
LOCAL_COMMAND_ALLOWLIST = _csv(
    "XIAOZHI_LOCAL_COMMAND_ALLOWLIST",
    "date,uptime,hostname,whoami,df,free,ip,iwgetid,vcgencmd",
)
LOCAL_COMMAND_UNSAFE = _bool("XIAOZHI_LOCAL_COMMAND_UNSAFE", "false")
LOCAL_COMMAND_USE_SHELL = _bool("XIAOZHI_LOCAL_COMMAND_USE_SHELL", "false")
LOCAL_COMMAND_TIMEOUT_SEC = _float("XIAOZHI_LOCAL_COMMAND_TIMEOUT_SEC", "5")
LOCAL_COMMAND_CHECK_INTERVAL_SEC = _float("XIAOZHI_LOCAL_COMMAND_CHECK_INTERVAL_SEC", "5")
LOCAL_COMMAND_OUTPUT_LIMIT = _int("XIAOZHI_LOCAL_COMMAND_OUTPUT_LIMIT", "4000")

# MCP web tools
WEB_TOOLS_ENABLED = _bool("XIAOZHI_WEB_TOOLS_ENABLED", "true")
WEB_TOOL_PROXY = _get("XIAOZHI_WEB_TOOL_PROXY")
WEB_TOOL_TIMEOUT_SEC = _float("XIAOZHI_WEB_TOOL_TIMEOUT_SEC", "15")
WEB_TOOL_TEXT_LIMIT = _int("XIAOZHI_WEB_TOOL_TEXT_LIMIT", "6000")
WEB_TOOL_LINK_LIMIT = _int("XIAOZHI_WEB_TOOL_LINK_LIMIT", "30")
WEB_SEARCH_RESULT_LIMIT = _int("XIAOZHI_WEB_SEARCH_RESULT_LIMIT", _get("XIAOZHI_GOOGLE_SEARCH_RESULT_LIMIT", "5"))
GOOGLE_SEARCH_API_KEY = _get("XIAOZHI_GOOGLE_SEARCH_API_KEY")
GOOGLE_SEARCH_ENGINE_ID = _get("XIAOZHI_GOOGLE_SEARCH_ENGINE_ID")

# Raspberry Pi camera MCP tool
CAMERA_TOOL_ENABLED = _bool("XIAOZHI_CAMERA_TOOL_ENABLED", "false")
CAMERA_COMMAND = _get("XIAOZHI_CAMERA_COMMAND")
CAMERA_VIEWFINDER_COMMAND = _get("XIAOZHI_CAMERA_VIEWFINDER_COMMAND")
USB_CAMERA_DEVICE = _get("XIAOZHI_USB_CAMERA_DEVICE", "auto") or "auto"
USB_CAMERA_SIZE = _get("XIAOZHI_USB_CAMERA_SIZE")
CAMERA_INDEX = max(0, _int("XIAOZHI_CAMERA_INDEX", "0"))
CAMERA_WIDTH = max(160, min(1280, _int("XIAOZHI_CAMERA_WIDTH", "1280")))
CAMERA_HEIGHT = max(120, min(960, _int("XIAOZHI_CAMERA_HEIGHT", "960")))
CAMERA_QUALITY = max(30, min(95, _int("XIAOZHI_CAMERA_QUALITY", "90")))
CAMERA_WARMUP_MS = max(0, min(5000, _int("XIAOZHI_CAMERA_WARMUP_MS", "2000")))
CAMERA_TIMEOUT_SEC = max(2.0, _float("XIAOZHI_CAMERA_TIMEOUT_SEC", "15"))
CAMERA_VISION_TIMEOUT_SEC = max(
    5.0, min(180.0, _float("XIAOZHI_CAMERA_VISION_TIMEOUT_SEC", "60"))
)
CAMERA_VIEWFINDER_WIDTH = max(
    320, min(1280, _int("XIAOZHI_CAMERA_VIEWFINDER_WIDTH", "640"))
)
CAMERA_VIEWFINDER_HEIGHT = max(
    240, min(960, _int("XIAOZHI_CAMERA_VIEWFINDER_HEIGHT", "480"))
)
CAMERA_VIEWFINDER_FPS = max(
    1, min(12, _int("XIAOZHI_CAMERA_VIEWFINDER_FPS", "5"))
)
CAMERA_VIEWFINDER_QUALITY = max(
    40, min(90, _int("XIAOZHI_CAMERA_VIEWFINDER_QUALITY", "75"))
)
CAMERA_VIEWFINDER_READY_TIMEOUT_SEC = max(
    3.0, min(20.0, _float("XIAOZHI_CAMERA_VIEWFINDER_READY_TIMEOUT_SEC", "10"))
)
CAMERA_MAX_FRAME_BYTES = max(
    256 * 1024, min(5 * 1024 * 1024, _int("XIAOZHI_CAMERA_MAX_FRAME_BYTES", str(2 * 1024 * 1024)))
)
CAMERA_OUTPUT_DIR = _get("XIAOZHI_CAMERA_OUTPUT_DIR", "data/camera")
CAMERA_KEEP_CAPTURES = max(1, _int("XIAOZHI_CAMERA_KEEP_CAPTURES", "10"))
CAMERA_AUTOFOCUS = _bool("XIAOZHI_CAMERA_AUTOFOCUS", "true")
CAMERA_AUTOFOCUS_RANGE = _get("XIAOZHI_CAMERA_AUTOFOCUS_RANGE", "full")
if CAMERA_AUTOFOCUS_RANGE not in ("normal", "macro", "full"):
    CAMERA_AUTOFOCUS_RANGE = "full"
CAMERA_AUTOFOCUS_SPEED = _get("XIAOZHI_CAMERA_AUTOFOCUS_SPEED", "fast")
if CAMERA_AUTOFOCUS_SPEED not in ("normal", "fast"):
    CAMERA_AUTOFOCUS_SPEED = "fast"
CAMERA_PREVIEW_SECONDS = max(
    0.5, min(30.0, _float("XIAOZHI_CAMERA_PREVIEW_SECONDS", "2"))
)
CAMERA_USER_PHOTO_PREVIEW_SECONDS = max(
    0.5, min(30.0, _float("XIAOZHI_CAMERA_USER_PHOTO_PREVIEW_SECONDS", "2"))
)
CAMERA_DOUBLE_CLICK_SECONDS = max(
    0.20, min(0.80, _float("XIAOZHI_CAMERA_DOUBLE_CLICK_SECONDS", "0.38"))
)
