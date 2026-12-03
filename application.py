"""
Application — main state machine orchestrating all subsystems.

States: activating → idle → connecting → listening → speaking → idle

Interaction model: push-to-wake (button press or wake word starts auto-listen,
server-side VAD controls when listening stops).

Device pairing: On first boot, the device contacts the OTA API to obtain a
verification code. The user enters this code on xiaozhi.me to bind the device.
Once paired, websocket credentials are stored locally for future connections.

Coordinates: WhisplayBoard, UIRenderer, AudioRecorder, AudioPlayer,
             OpusEncoder/Decoder, XiaoZhiClient, OtaClient,
             BatteryMonitor, LedController
"""

import asyncio
import logging
import os
import signal
import string
import time
from typing import Any

import config
from canvas.scene import DRAW_TOOL_DESCRIPTION, DRAW_TOOL_SCHEMA
from hardware.battery import BatteryMonitor
from hardware.network import NetworkMonitor
from hardware.led_controller import LedController
from hardware.whisplay_daemon import create_whisplay_hardware
from hardware.whisplay_model import detect_plus_output
from hardware.usb_camera import is_capture_device, usb_camera_device
from display.plus_ui import WhisplayPlusUI
from display.text_utils import clean_user_text
from display.ui_renderer import UIRenderer
from audio.audio_codec import OpusEncoder, OpusDecoder
from audio.audio_recorder import AudioRecorder
from audio.audio_player import AudioPlayer
from audio.barge_in import BargeInDetector
from protocol.websocket_client import XiaoZhiClient
from protocol.mqtt_client import XiaoZhiMqttClient
from protocol.mcp_handler import McpHandler
from protocol.local_command_tool import (
    CHECK_COMMAND_DESCRIPTION,
    CHECK_COMMAND_INPUT_SCHEMA,
    DESCRIPTION as LOCAL_COMMAND_DESCRIPTION,
    INPUT_SCHEMA as LOCAL_COMMAND_INPUT_SCHEMA,
    STOP_COMMAND_DESCRIPTION,
    STOP_COMMAND_INPUT_SCHEMA,
    check_command,
    is_enabled as local_command_is_enabled,
    run_local_command,
    stop_all_commands,
    stop_command,
)
from protocol.web_tools import (
    FETCH_WEBPAGE_DESCRIPTION,
    FETCH_WEBPAGE_INPUT_SCHEMA,
    WEB_SEARCH_DESCRIPTION,
    WEB_SEARCH_INPUT_SCHEMA,
    fetch_webpage,
    is_enabled as web_tools_is_enabled,
    web_search,
)
from protocol.camera_tool import (
    CAMERA_CAPTURE_DESCRIPTION,
    CAMERA_CAPTURE_INPUT_SCHEMA,
    PENDING_SELECTED_PHOTO_DESCRIPTION,
    CameraViewfinder,
    analyze_selected_photo,
    capture_photo,
    configure_vision,
    is_enabled as camera_tool_is_enabled,
    native_viewfinder_available,
)
from protocol.ota_client import OtaClient
from iot.thing_manager import ThingManager
from iot.things.speaker import Speaker

log = logging.getLogger("app")

_IGNORABLE_STT_CHARS = set(string.punctuation) | set("，。！？；：、“”‘’（）【】《》·…—-～ \t\r\n")


def _is_ignorable_stt(text: str) -> bool:
    return not text or all(ch in _IGNORABLE_STT_CHARS for ch in text.strip())


class Application:
    """Main application controller."""

    # States
    ACTIVATING = "activating"
    IDLE = "idle"
    CONNECTING = "connecting"
    LISTENING = "listening"
    SPEAKING = "speaking"
    CAMERA = "camera"

    def __init__(self):
        # Hardware
        self.board: Any = None
        self.led: LedController | None = None
        self._plus_button = None
        self.battery = BatteryMonitor()
        self.network = NetworkMonitor()

        # Display
        self.display: UIRenderer | WhisplayPlusUI | None = None

        # Audio
        self.recorder = AudioRecorder()
        self.player = AudioPlayer()
        self._barge_in = BargeInDetector(
            min_rms=config.BARGE_IN_MIN_RMS,
            required_frames=config.BARGE_IN_REQUIRED_FRAMES,
            warmup_ms=config.BARGE_IN_WARMUP_MS,
        )
        self.player.on_pcm_written = self._on_speaker_pcm_written
        self.encoder = OpusEncoder(frame_duration_ms=60)
        self.decoder = OpusDecoder(frame_duration_ms=60)

        # IoT
        self.thing_manager = ThingManager()
        self.speaker = Speaker()
        self.thing_manager.register(self.speaker)

        # Protocol
        self.ota = OtaClient(
            ota_url=config.OTA_URL,
            device_id=config.DEVICE_ID,
            client_id=config.CLIENT_ID,
        )
        self.client = None  # Set in _activate_and_connect (WebSocket or MQTT)
        self.mcp = McpHandler(lambda name: self._update_display(tool_name=name))
        if local_command_is_enabled():
            self.mcp.register(
                "local_command",
                self._run_local_command_with_display,
                description=LOCAL_COMMAND_DESCRIPTION,
                input_schema=LOCAL_COMMAND_INPUT_SCHEMA,
            )
            self.mcp.register(
                "checkCommand",
                self._check_command_with_display,
                description=CHECK_COMMAND_DESCRIPTION,
                input_schema=CHECK_COMMAND_INPUT_SCHEMA,
            )
            self.mcp.register(
                "stopCommand",
                self._stop_command_with_display,
                description=STOP_COMMAND_DESCRIPTION,
                input_schema=STOP_COMMAND_INPUT_SCHEMA,
            )
        if web_tools_is_enabled():
            self.mcp.register(
                "fetch_webpage",
                self._fetch_webpage_with_display,
                description=FETCH_WEBPAGE_DESCRIPTION,
                input_schema=FETCH_WEBPAGE_INPUT_SCHEMA,
            )
            self.mcp.register(
                "web_search",
                self._web_search_with_display,
                description=WEB_SEARCH_DESCRIPTION,
                input_schema=WEB_SEARCH_INPUT_SCHEMA,
            )
        if camera_tool_is_enabled():
            self.mcp.register(
                "self.camera.take_photo",
                self._capture_photo_with_display,
                description=CAMERA_CAPTURE_DESCRIPTION,
                input_schema=CAMERA_CAPTURE_INPUT_SCHEMA,
            )

        # State
        self._state = self.IDLE
        self._recording_task: asyncio.Task | None = None
        self._receive_task: asyncio.Task | None = None
        self._running = False
        self._tts_text_buffer: str = ""
        self._tts_audio_frames = 0
        self._reconnecting = False  # Prevent concurrent reconnect storms
        self._reconnect_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client_tasks: set[asyncio.Task] = set()
        self._keep_listening = False  # Auto-restart listening after TTS
        self._listen_after_connect = False  # Auto-start listening after reconnect
        self._last_late_ignorable_stt_at = 0.0
        self._terminal_clear_task: asyncio.Task | None = None
        self._terminal_shown_at: float | None = None
        self._button_click_task: asyncio.Task | None = None
        self._button_hold_task: asyncio.Task | None = None
        self._plus_talk_task: asyncio.Task | None = None
        self._robot_button_down = False
        self._robot_button_rotated = False
        self._robot_second_click = False
        self._camera_viewfinder: CameraViewfinder | None = None
        self._camera_capture_task: asyncio.Task | None = None
        self._camera_monitor_task: asyncio.Task | None = None
        self._camera_available = False
        self._pending_photo_for_next_input = False

    @property
    def state(self) -> str:
        return self._state

    def _set_state(self, new_state: str):
        if new_state != self._state:
            log.info("state: %s → %s", self._state, new_state)
            self._state = new_state
            if self.led:
                self.led.set_state(new_state)
            self._update_display(activity=new_state)

    # ==================== Lifecycle ====================
    async def start(self):
        """Initialize hardware and start all subsystems."""
        self._running = True
        self._loop = asyncio.get_running_loop()

        plus_output = detect_plus_output()
        if plus_output is not None:
            self._start_plus(plus_output)
        else:
            self._start_spi()
        if camera_tool_is_enabled():
            self._camera_monitor_task = asyncio.create_task(self._monitor_cameras())

        await self.battery.start()
        await self.network.start()
        asyncio.create_task(self._status_display_loop())

        self._update_display(status="xiaozhi", text="Starting...")
        await self._activate_and_connect()
        log.info("application started")

    def _start_plus(self, output: str):
        log.info("Whisplay Plus detected on %s", output)
        # The Plus ES8389 playback path requires 48 kHz on Raspberry Pi OS.
        # SoX converts the decoded mono stream before handing it to ALSA.
        self.player.alsa_output_format = (48000, 2)
        try:
            self.display = WhisplayPlusUI(
                output,
                on_talk=self._on_plus_talk,
                on_exit=self._on_exit_request,
                speaker=self.speaker,
                on_camera=self._on_plus_camera if camera_tool_is_enabled() else None,
                on_canvas_selection=self._on_canvas_selection,
            )
            scene = self.display.canvas.scene
            self.mcp.register("self.canvas.draw", scene.draw, description=DRAW_TOOL_DESCRIPTION,
                              input_schema=DRAW_TOOL_SCHEMA)
            self.mcp.register("self.canvas.undo", scene.undo, description="Undo the latest canvas drawing.")
            self.mcp.register("self.canvas.clear", scene.clear, description="Clear the canvas.")
            self.display.update(activity=self._state)
            self.display.start()
        except Exception as exc:
            log.error("Plus UI unavailable; launch from the desktop after running install.sh: %s", exc)

        try:
            from hardware.plus_button import WhisplayPlusButton
            self._plus_button = WhisplayPlusButton(
                lambda: self._on_plus_talk(physical=True)
            )
        except Exception as exc:
            log.warning("Plus physical button unavailable: %s", exc)

    def _on_plus_camera(self):
        if not self._running:
            return
        if self._camera_capture_task and not self._camera_capture_task.done():
            return
        action = self._capture_user_photo if self._camera_viewfinder else self._enter_camera_viewfinder
        self._camera_capture_task = asyncio.create_task(action())

    def _on_canvas_selection(self):
        if self._state == self.IDLE:
            self._on_plus_talk()

    def _on_plus_talk(self, *, physical=False):
        if self._running and (self._plus_talk_task is None or self._plus_talk_task.done()):
            action = self._handle_button_press
            if physical and self._camera_available:
                action = self._handle_button_click_event
            self._plus_talk_task = asyncio.create_task(action())

    def _start_spi(self):
        # Keep the regular HAT's daemon and standalone SPI paths.
        try:
            self.board = create_whisplay_hardware()
            self.led = LedController(self.board)
            self.led.set_state(self.IDLE)
        except Exception as e:
            log.error("hardware init failed: %s", e)
            log.info("running without hardware (display/LED disabled)")

        # Init display
        if self.board:
            self.display = UIRenderer(self.board, font_path=config.FONT_PATH)
            self.display.start()
            self.display.update(activity=self._state)
            self.board.set_backlight(config.LCD_BRIGHTNESS)

        # Setup button callbacks
        if self.board:
            self.board.on_button_press(self._on_button_press)
            self.board.on_button_release(self._on_button_release)
            if hasattr(self.board, "on_exit_request"):
                self.board.on_exit_request(self._on_exit_request)
            if hasattr(self.board, "on_focus_revoked"):
                self.board.on_focus_revoked(self._on_focus_revoked)

    async def stop(self):
        """Shutdown all subsystems."""
        if not self._running:
            return
        self._running = False
        self._keep_listening = False

        if self._plus_button:
            try:
                self._plus_button.stop()
            except Exception:
                log.exception("failed to release Plus button")

        tasks = self._client_tasks | {
            task for task in (
                self._recording_task, self._receive_task, self._reconnect_task,
                self._terminal_clear_task, self._button_click_task, self._button_hold_task,
                self._camera_capture_task, self._camera_monitor_task, self._plus_talk_task,
            ) if task is not None
        }
        for task in tasks:
            task.cancel()
        self.recorder.stop()
        await asyncio.gather(*tasks, return_exceptions=True)

        cleanup = [self.player.abort(), self.battery.stop(), self.network.stop(), stop_all_commands()]
        if self._camera_viewfinder:
            cleanup.append(self._camera_viewfinder.stop())
            self._camera_viewfinder = None
        if self.client:
            cleanup.append(self.client.disconnect())
        if isinstance(self.display, WhisplayPlusUI):
            cleanup.append(self.display.stop())

        if isinstance(self.display, UIRenderer):
            self.display.stop()
        if self.board:
            # In daemon mode, backlight is global and managed by daemon desktop.
            if not getattr(self.board, "managed_by_daemon", False):
                try:
                    self.board.set_backlight(0)
                except Exception as e:
                    log.debug("set_backlight during shutdown failed: %s", e)
            try:
                self.board.cleanup()
            except Exception as e:
                log.debug("board cleanup during shutdown failed: %s", e)

        for result in await asyncio.gather(*cleanup, return_exceptions=True):
            if isinstance(result, Exception):
                log.error("shutdown cleanup failed: %s", result)
        log.info("application stopped")

    # ==================== Activation & Connection ====================
    async def _activate_and_connect(self, *, silent: bool = False):
        """Ensure device is paired, then connect (WebSocket preferred, MQTT fallback).

        If XIAOZHI_WS_URL is configured, connect directly without OTA.
        Otherwise, use OTA to obtain credentials (MQTT credentials rotate per
        OTA request, so we always fetch fresh ones).
        """
        # Clean up old client before creating a new one
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None

        # Cancel old receive task
        if self._receive_task:
            self._receive_task.cancel()
            self._receive_task = None

        # Direct WebSocket mode — bypass OTA entirely
        if config.WS_URL:
            log.info("using direct WebSocket: %s", config.WS_URL)
            client = XiaoZhiClient()
            client.ws_url = config.WS_URL
            client.ws_token = config.WS_TOKEN or ""
            client.device_id = config.DEVICE_ID or self.ota.device_id
            client.client_id = config.CLIENT_ID or self.ota.client_id
            self.client = client
            self._wire_callbacks()
            return await self._connect(silent=silent)

        # Always check with OTA server first to verify device is still paired.
        # If server says activation needed, saved credentials are stale.
        log.info("checking device status with OTA server...")
        try:
            paired = await asyncio.get_event_loop().run_in_executor(
                None, self.ota.check_version
            )
            if paired:
                log.info("OTA confirmed device is paired")
                # OtaClient.check_version already saved fresh credentials
                creds = OtaClient.load_credentials()
            else:
                # Server requires (re-)activation — clear stale credentials
                log.info("OTA requires activation, entering pairing flow")
                await self._run_activation()
                creds = OtaClient.load_credentials()
        except Exception as e:
            log.warning("OTA check failed: %s, falling back to saved credentials", e)
            creds = OtaClient.load_credentials()

        if not creds:
            log.error("no credentials available after activation")
            return False

        # Choose protocol: WebSocket preferred (matching py-xiaozhi).
        # MQTT as fallback if no WebSocket credentials.
        if creds.get("ws_url"):
            ws_token = creds.get("ws_token") or "test-token"
            log.info("using WebSocket transport (url=%s)", creds["ws_url"])
            client = XiaoZhiClient()
            client.ws_url = creds["ws_url"]
            client.ws_token = ws_token
            client.device_id = creds.get("device_id", "")
            client.client_id = creds.get("client_id", "")
        elif creds.get("mqtt_endpoint") and creds.get("mqtt_publish_topic"):
            log.info("using MQTT transport (endpoint=%s)", creds["mqtt_endpoint"])
            client = XiaoZhiMqttClient()
            client.endpoint = creds["mqtt_endpoint"]
            client.mqtt_client_id = creds.get("mqtt_client_id", "")
            client.username = creds.get("mqtt_username", "")
            client.password = creds.get("mqtt_password", "")
            client.publish_topic = creds.get("mqtt_publish_topic", "")
            client.subscribe_topic = creds.get("mqtt_subscribe_topic")
            client.device_id = creds.get("device_id", "")
            client.client_id = creds.get("client_id", "")
        else:
            log.error("no valid transport credentials")
            return False

        self.client = client
        self._wire_callbacks()
        return await self._connect(silent=silent)

    def _wire_callbacks(self):
        """Wire protocol callbacks to application handlers."""
        # MQTT schedules callbacks outside the receive loop. Track those tasks
        # too so shutdown cannot leave an active TTS or camera request behind.
        def track(handler):
            async def callback(*args):
                if not self._running:
                    return
                task = asyncio.current_task()
                self._client_tasks.add(task)
                try:
                    return await handler(*args)
                finally:
                    self._client_tasks.discard(task)
            return callback

        self.client.on_stt = track(self._on_stt)
        self.client.on_llm_emotion = track(self._on_llm_emotion)
        self.client.on_tts_start = track(self._on_tts_start)
        self.client.on_tts_audio = track(self._on_tts_audio)
        self.client.on_tts_sentence_start = track(self._on_tts_sentence_start)
        self.client.on_tts_stop = track(self._on_tts_stop)
        self.client.on_listen_stop = track(self._on_listen_stop)
        self.client.on_mcp = track(self._on_mcp)
        self.client.on_iot = track(self._on_iot)
        self.client.on_goodbye = track(self._on_goodbye)
        self.client.on_disconnected = track(self._on_disconnected)

    async def _run_activation(self):
        """OTA activation: get verification code, show on screen, poll until paired."""
        self._set_state(self.ACTIVATING)
        self._update_display(status="Activating...", emoji="🔗")

        retry_delay = 5
        while self._running:
            try:
                paired = await asyncio.get_event_loop().run_in_executor(
                    None, self.ota.check_version
                )
                if paired:
                    log.info("device already paired")
                    return

                if self.ota.activation_code:
                    code = self.ota.activation_code
                    msg = self.ota.activation_message or "Enter this code on xiaozhi.me"
                    log.info("activation code: %s", code)
                    self._update_display(
                        status="Pairing",
                        emoji="🔗",
                        text=f"Verification code:\n\n    {code}\n\n{msg}",
                    )

                    # Poll activate endpoint until success
                    await self._poll_activation()

                    # Re-check to get websocket config
                    paired = await asyncio.get_event_loop().run_in_executor(
                        None, self.ota.check_version
                    )
                    if paired:
                        log.info("pairing complete")
                        return
                else:
                    log.warning("no activation code and no ws config")

            except Exception as e:
                log.error("activation error: %s", e)
                self._update_display(
                    status="Activation failed", emoji="❌",
                    text=f"Error: {e}\nRetrying in {retry_delay}s...",
                )

            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 30)

    async def _poll_activation(self):
        """Poll the activate endpoint until user completes binding."""
        poll_interval = 3
        max_polls = 200  # ~10 min
        for i in range(max_polls):
            if not self._running:
                return
            result = await asyncio.get_event_loop().run_in_executor(
                None, self.ota.activate
            )
            if result == "ok":
                return
            elif result == "error":
                # Wait longer on errors
                await asyncio.sleep(10)
            else:
                # pending
                await asyncio.sleep(poll_interval)
        log.warning("activation polling timed out")

    async def _connect(self, *, silent: bool = False) -> bool:
        """Connect to XiaoZhi server with retry.

        ``silent`` keeps the current idle screen during automatic reconnects so
        a periodic server-side idle close does not flash status text.
        """
        self._set_state(self.CONNECTING)
        if not silent:
            self._update_display(status="Connecting...", emoji="🔄")

        retry_delay = 2
        max_retries = 10
        attempt = 0
        while self._running and attempt < max_retries:
            attempt += 1
            try:
                await self.client.connect()
                self._set_state(self.IDLE)
                if not silent:
                    self._update_display(
                        status="Connected", emoji="😄", text="Press button to wake..."
                    )

                # Start receive loop
                self._receive_task = asyncio.create_task(self.client.receive_loop())

                # Send IoT descriptors and initial states
                await self._send_iot_descriptors()

                # If button was pressed before reconnect, auto-start listening
                if self._listen_after_connect:
                    self._listen_after_connect = False
                    self._keep_listening = True
                    await self._start_listening()
                return True
            except Exception as e:
                log.warning("connect failed (%d/%d): %s, retrying in %ds", attempt, max_retries, e, retry_delay)
                if not silent:
                    self._update_display(
                        status="Disconnected", emoji="❌",
                        text=f"Retry {attempt}/{max_retries} in {retry_delay}s...\n{e}"
                    )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 30)

        if self._running:
            log.error("connect failed after %d attempts", max_retries)
            self._set_state(self.IDLE)
            self._update_display(status="Disconnected", emoji="❌", text="Press button to retry...")
        return False

    async def _on_goodbye(self):
        """Server sent goodbye — session ended gracefully. Don't reconnect."""
        log.info("goodbye received, ending conversation")
        self._keep_listening = False
        await self._stop_listening()
        await self.player.stop()
        self._set_state(self.IDLE)
        self._update_display(status="Connected", emoji="😄", text="Press button to wake...")

    async def _on_disconnected(self):
        """Handle server disconnection."""
        if not self._running or self._reconnecting:
            return
        # If server ended session (goodbye or graceful close), just go idle
        if self.client and getattr(self.client, '_goodbye_received', False):
            log.info("session ended gracefully, not reconnecting")
            self._set_state(self.IDLE)
            self._update_display(status="xiaozhi", emoji="\U0001f604", text="Press button to wake...")
            return
        if (
            self._state == self.SPEAKING
            and self._last_late_ignorable_stt_at
            and time.monotonic() - self._last_late_ignorable_stt_at < 5
        ):
            log.info(
                "server closed after late empty STT during speaking; "
                "draining %d TTS audio frames without reconnect",
                self._tts_audio_frames,
            )
            self._keep_listening = False
            await self._stop_listening()
            await self.player.stop()
            self._set_state(self.IDLE)
            self._update_display(status="Connected", emoji="\U0001f604", text="Press button to wake...")
            return
        # Reconnect immediately during an active turn; idle sessions are
        # handled below so the device is ready for the next button press.
        if self._state == self.LISTENING:
            self._schedule_reconnect()
        elif self._state == self.SPEAKING:
            log.info(
                "server closed while speaking; draining %d TTS audio frames without reconnect",
                self._tts_audio_frames,
            )
            self._keep_listening = False
            await self._stop_listening()
            await self.player.stop()
            self._set_state(self.IDLE)
            self._update_display(status="Connected", emoji="\U0001f604", text="Press button to wake...")
        else:
            self._set_state(self.IDLE)
            if config.IS_LUCKFOX:
                # The Luckfox is mains-powered and the server closes idle
                # sessions after about a minute. Reconnect in the background
                # so the device stays ready without a button press; leave the
                # idle screen untouched to avoid status flicker.
                log.info("idle disconnect, reconnecting silently")
                self._schedule_reconnect(silent=True)
            else:
                # Preserve the Raspberry Pi behavior: wait for a button press.
                log.info("idle disconnect, waiting for button press to reconnect")
                self._update_display(
                    status="xiaozhi", emoji="\U0001f604", text="Press button to wake..."
                )

    def _schedule_reconnect(self, *, silent: bool = False, resume_listening: bool = False):
        """Schedule reconnect outside protocol receive-loop callbacks."""
        if self._reconnect_task and not self._reconnect_task.done():
            if resume_listening:
                self._listen_after_connect = True
            return

        async def _runner():
            try:
                await self._reconnect(silent=silent, resume_listening=resume_listening)
            finally:
                self._reconnect_task = None

        self._reconnect_task = asyncio.create_task(_runner())

    async def _reconnect(self, *, silent: bool = False, resume_listening: bool = False):
        """Reconnect to server (called from disconnect handler or button press)."""
        if self._reconnecting:
            return
        self._reconnecting = True
        self._keep_listening = False
        if resume_listening:
            self._listen_after_connect = True
        try:
            log.warning("disconnected from server, reconnecting...")
            await self._stop_listening()
            await self.player.stop()
            if not silent:
                self._set_state(self.IDLE)
                self._update_display(status="Reconnecting...", emoji="🔄", text="")
            await asyncio.sleep(2)  # Brief delay before reconnecting
            await self._activate_and_connect(silent=silent)
        except Exception as e:
            log.error("reconnect failed: %s", e)
            self._update_display(status="Disconnected", emoji="❌", text=str(e))
        finally:
            self._reconnecting = False

    # ==================== Button Events ====================
    def _on_button_press(self):
        """Button pressed — resolve a normal click or camera double-click."""
        if self._loop:
            self._loop.call_soon_threadsafe(
                asyncio.ensure_future, self._handle_physical_button_down()
            )

    def _on_button_release(self):
        if self._loop:
            self._loop.call_soon_threadsafe(
                asyncio.ensure_future, self._handle_physical_button_up()
            )

    async def _handle_physical_button_down(self):
        if config.DISPLAY_UI_STYLE != "robot" or self._camera_viewfinder is not None:
            await self._handle_button_click_event()
            return
        if self._robot_button_down:
            return
        self._robot_button_down = True
        self._robot_button_rotated = False
        pending = self._button_click_task
        self._robot_second_click = pending is not None and not pending.done()
        if self._robot_second_click:
            pending.cancel()
            self._button_click_task = None
        self._button_hold_task = asyncio.create_task(self._rotate_on_button_hold())

    async def _rotate_on_button_hold(self):
        try:
            await asyncio.sleep(0.65)
            if self._robot_button_down:
                self._robot_button_rotated = True
                if self.display:
                    self.display.rotate_robot_view()
        except asyncio.CancelledError:
            pass

    async def _handle_physical_button_up(self):
        if not self._robot_button_down:
            return
        self._robot_button_down = False
        if self._button_hold_task:
            self._button_hold_task.cancel()
            self._button_hold_task = None
        if not self._robot_button_rotated:
            if self._robot_second_click:
                await self._enter_camera_viewfinder()
            else:
                await self._handle_button_click_event()

    def _on_exit_request(self):
        """Close the desktop window or release the daemon's foreground app."""
        log.info("exit requested, shutting down")
        os.kill(os.getpid(), signal.SIGTERM)

    def _on_focus_revoked(self, _payload=None):
        """Daemon revoked foreground focus; exit app process."""
        log.info("focus revoked by daemon, shutting down")
        os.kill(os.getpid(), signal.SIGTERM)

    async def _handle_button_click_event(self):
        if self._camera_viewfinder is not None:
            if self._camera_capture_task is None or self._camera_capture_task.done():
                self._camera_capture_task = asyncio.create_task(self._capture_user_photo())
            return

        pending = self._button_click_task
        if pending is not None and not pending.done():
            pending.cancel()
            self._button_click_task = None
            await self._enter_camera_viewfinder()
            return

        self._button_click_task = asyncio.create_task(self._dispatch_single_button_click())

    async def _dispatch_single_button_click(self):
        current = asyncio.current_task()
        try:
            await asyncio.sleep(config.CAMERA_DOUBLE_CLICK_SECONDS)
            await self._handle_button_press()
        except asyncio.CancelledError:
            return
        finally:
            if self._button_click_task is current:
                self._button_click_task = None

    async def _monitor_cameras(self):
        native = await asyncio.to_thread(native_viewfinder_available)
        while self._running:
            usb = None if config.CAMERA_VIEWFINDER_COMMAND else usb_camera_device()
            available = native or usb is not None
            if available != self._camera_available:
                self._camera_available = available
                if isinstance(self.display, WhisplayPlusUI):
                    self.display.set_camera_available(available)

            viewfinder = self._camera_viewfinder
            if viewfinder is not None and viewfinder.process is not None:
                disconnected = (
                    viewfinder.usb_device is not None and not is_capture_device(viewfinder.usb_device)
                )
                capture = self._camera_capture_task
                capturing = capture is not None and not capture.done()
                if disconnected or (viewfinder.ended and not capturing):
                    if capturing:
                        capture.cancel()
                        await asyncio.gather(capture, return_exceptions=True)
                        self._camera_capture_task = None
                    await viewfinder.stop()
                    self._camera_viewfinder = None
                    if self.display:
                        self.display.clear_photo()
                    self._set_state(self.IDLE)
                    status = "Camera disconnected" if disconnected else "Viewfinder stopped"
                    self._update_display(status=status, emoji="❌", text="")
            await asyncio.sleep(0.5)

    async def _enter_camera_viewfinder(self):
        if not camera_tool_is_enabled() or self._camera_viewfinder is not None:
            return
        self._keep_listening = False
        if self._state == self.SPEAKING:
            await self.player.abort()
            await self._stop_listening()
        elif self._state == self.LISTENING:
            await self._stop_listening(notify_server=True)
        if self.client and self.client.connected and self._state in (self.SPEAKING, self.LISTENING):
            try:
                await self.client.send_abort()
            except Exception:
                log.exception("failed to abort conversation before camera viewfinder")

        self._set_state(self.CAMERA)
        self._update_display(status="Camera", emoji="📷", text="Starting viewfinder...")
        viewfinder = CameraViewfinder(frame_callback=self._show_camera_viewfinder_frame)
        self._camera_viewfinder = viewfinder
        try:
            await viewfinder.start()
        except Exception as exc:
            self._camera_viewfinder = None
            self._set_state(self.IDLE)
            self._update_display(status="Camera error", emoji="❌", text=str(exc))
            log.exception("failed to start camera viewfinder")

    def _show_camera_viewfinder_frame(self, jpeg: bytes):
        if self.display:
            self.display.show_photo_bytes(jpeg, duration=2.0, caption="Press once to capture")

    async def _capture_user_photo(self):
        viewfinder = self._camera_viewfinder
        if viewfinder is None:
            return
        self._update_display(status="Camera", emoji="📷", text="Capturing...")
        try:
            path = await viewfinder.capture()
            self._camera_viewfinder = None
            log.info("user captured photo: %s", path)
            if self.display:
                self.display.show_photo(
                    str(path), duration=config.CAMERA_USER_PHOTO_PREVIEW_SECONDS
                )
            self._set_state(self.IDLE)
            self._update_display(
                status="Photo saved",
                emoji="✅",
                text="Photo attached. Tell Xiaozhi what to do with it.",
            )
            # The gateway caches MCP tool descriptions for each connection.
            # Mark the photo as an active attachment, then establish a fresh
            # session so the next utterance sees that context. Reconnecting also
            # guarantees auto-listen after captures made from the dormant state.
            self.mcp.update_description(
                "self.camera.take_photo",
                PENDING_SELECTED_PHOTO_DESCRIPTION,
            )
            self._pending_photo_for_next_input = True
            self._schedule_reconnect(silent=True, resume_listening=True)
        except Exception as exc:
            self._camera_viewfinder = None
            try:
                await viewfinder.stop()
            except Exception:
                pass
            if self.display:
                self.display.clear_photo()
            self._set_state(self.IDLE)
            self._update_display(status="Camera error", emoji="❌", text=str(exc))
            log.exception("failed to capture user photo")
        finally:
            self._camera_capture_task = None

    async def _handle_button_press(self):
        # If disconnected, trigger reconnect and auto-listen after
        if not self.client or not self.client.connected:
            if self._reconnecting:
                # A background reconnect is already running; listen once done.
                self._listen_after_connect = True
            else:
                self._schedule_reconnect(resume_listening=True)
            return

        if self._state == self.SPEAKING:
            # Abort current TTS and start new listen
            await self.player.abort()
            await self._stop_listening()
            self._keep_listening = True
            # Change local state before sending abort so a prompt late
            # tts/stop cannot tear down the new listening turn.
            self._set_state(self.LISTENING)
            await self.client.send_abort()
            await self._start_listening()
            return

        if self._state == self.IDLE:
            self._keep_listening = True  # Enable auto-listen cycle
            await self._start_listening()

    # ==================== Listening ====================
    async def _start_listening(self):
        """Enter auto-listen mode. Server VAD controls when listening ends."""
        if not self.client or not self.client.connected:
            self._keep_listening = False
            self._set_state(self.IDLE)
            return
        self._set_state(self.LISTENING)
        # Clear the idle call-to-action as soon as capture starts. Watercolor
        # captions prefer text over status, so leaving the old text in place
        # makes an active listener misleadingly say "Press button to wake...".
        self._update_display(status="Listening...", emoji="🎤", text="", activity="listening")
        self._tts_text_buffer = ""

        try:
            await self.client.send_listen_start(mode="auto")
        except Exception as e:
            log.warning("send listen_start failed: %s", e)
            self._keep_listening = False
            self._set_state(self.IDLE)
            self._update_display(status="xiaozhi", emoji="😄", text="Press button to wake...")
            # Server closed connection after TTS — treat as graceful goodbye
            if self.client:
                self.client._goodbye_received = True
            return
        self.recorder.start()
        self._recording_task = asyncio.create_task(self._stream_audio())

    async def _stop_listening(self, *, notify_server: bool = False):
        """Stop local recording.

        In auto/VAD mode the server already knows when listening has stopped.
        Echoing a listen_stop while the server is transitioning to TTS can make
        the gateway close the session before the answer audio finishes.
        """
        self.recorder.stop()
        if self._recording_task:
            self._recording_task.cancel()
            try:
                await self._recording_task
            except asyncio.CancelledError:
                pass
            self._recording_task = None
        if notify_server and self.client and self.client.connected:
            await self.client.send_listen_stop()

    async def _stream_audio(self):
        """Record PCM, encode to Opus, and send to server."""
        try:
            async for pcm_frame in self.recorder.read_frames(self.encoder.frame_bytes):
                if self._state != self.LISTENING:
                    break
                if self.display:
                    self.display.update_audio(
                        pcm_frame, config.AUDIO_INPUT_SAMPLE_RATE, "user"
                    )
                opus_data = self.encoder.encode(pcm_frame)
                await self.client.send_audio(opus_data)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error("audio streaming error: %s", e)

    async def _monitor_barge_in(self):
        """Capture during TTS and switch the same stream to listening on speech."""
        interrupted = False
        try:
            async for pcm_frame in self.recorder.read_frames(self.encoder.frame_bytes):
                if interrupted:
                    if self._state != self.LISTENING:
                        break
                    if self.display:
                        self.display.update_audio(
                            pcm_frame, config.AUDIO_INPUT_SAMPLE_RATE, "user"
                        )
                    await self.client.send_audio(self.encoder.encode(pcm_frame))
                    continue
                if self._state != self.SPEAKING:
                    break
                buffered = self._barge_in.process(pcm_frame)
                if buffered is None:
                    continue
                interrupted = await self._begin_voice_barge_in(buffered)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error("barge-in capture error: %s", e)

    async def _begin_voice_barge_in(self, buffered_frames: list[bytes]) -> bool:
        if self._state != self.SPEAKING or not self.client or not self.client.connected:
            return False
        log.info("voice barge-in detected")
        await self.player.abort()
        self._keep_listening = True
        self._set_state(self.LISTENING)
        self._update_display(status="Listening...", emoji="🎤", text="")
        try:
            # State changes first so the server's late tts/stop is ignored.
            await self.client.send_abort()
            await self.client.send_listen_start(mode="auto")
            for pcm_frame in buffered_frames:
                if self.display:
                    self.display.update_audio(
                        pcm_frame, config.AUDIO_INPUT_SAMPLE_RATE, "user"
                    )
                await self.client.send_audio(self.encoder.encode(pcm_frame))
            return True
        except Exception as e:
            log.warning("voice barge-in listen start failed: %s", e)
            self._keep_listening = False
            self._set_state(self.IDLE)
            self.recorder.stop()
            return False

    # ==================== Server Event Callbacks ====================
    async def _on_listen_stop(self):
        """Server-side VAD detected end of speech; stop recording."""
        if self._state == self.LISTENING:
            await self._stop_listening()
            self._update_display(status="Thinking...", emoji="\U0001f914", activity="thinking")
        elif self._state == self.IDLE:
            # Server sent listen stop while idle — end of conversation
            self._keep_listening = False

    async def _on_stt(self, text: str):
        """Received ASR result from server."""
        text = clean_user_text(text)
        log.info("STT: %s", text)
        if self._state != self.LISTENING:
            if _is_ignorable_stt(text):
                self._last_late_ignorable_stt_at = time.monotonic()
                log.info("ignored late/empty STT while %s: %r", self._state, text)
                return
            log.warning("received STT while %s, ignoring: %s", self._state, text)
            return
        if not text:
            log.info("ignored empty STT")
            return
        # Server recognized speech; stop recording (server VAD triggered)
        await self._stop_listening()
        self._update_display(status="Thinking...", emoji="🤔", activity="thinking")
        self._update_display(text=text, user_text=text)

    async def _on_llm_emotion(self, emoji: str):
        """Received emotion/emoji from LLM."""
        self._update_display(emoji=emoji)

    async def _on_tts_start(self):
        """TTS playback starting."""
        self._tts_audio_frames = 0
        self._tts_text_buffer = ""
        self._set_state(self.SPEAKING)
        self._update_display(status="Speaking...", new_assistant=True)
        self.player.start()
        if config.BARGE_IN_ENABLED:
            self._barge_in.reset()
            self.recorder.start()
            self._recording_task = asyncio.create_task(self._monitor_barge_in())

    async def _on_tts_audio(self, opus_data: bytes):
        """Received Opus TTS audio frame."""
        if self._state != self.SPEAKING:
            return
        try:
            pcm = self.decoder.decode(opus_data)
            self._tts_audio_frames += 1
            await self.player.put(pcm)
        except Exception as e:
            log.error("decode error: %s", e)

    def _on_speaker_pcm_written(self, pcm: bytes):
        """Drive echo tracking and watercolor from audio entering playback."""
        self._barge_in.update_speaker(pcm)
        if self.display:
            self.display.update_audio(
                pcm, config.AUDIO_OUTPUT_SAMPLE_RATE, "assistant"
            )

    async def _on_tts_sentence_start(self, text: str):
        """New TTS sentence starting."""
        if self._state != self.SPEAKING:
            return
        self._tts_text_buffer = self._append_tts_text(self._tts_text_buffer, text)
        self._update_display(text=self._tts_text_buffer, assistant_text=self._tts_text_buffer)

    def _append_tts_text(self, current: str, text: str) -> str:
        if not current:
            return text
        if not text:
            return current
        if self._needs_tts_join_space(current[-1], text[0]):
            return current + " " + text
        return current + text

    def _needs_tts_join_space(self, left: str, right: str) -> bool:
        if left.isspace() or right.isspace():
            return False
        if right in ",.!?:;%)]}，。！？：；、）】》":
            return False
        if left in "([{（【《":
            return False
        return left.isascii() and right.isascii() and (left.isalnum() or left in "%") and right.isalnum()

    async def _on_tts_stop(self):
        """TTS playback finished. Auto-restart listening if in conversation."""
        if self._state != self.SPEAKING:
            log.info("ignored late TTS stop while %s", self._state)
            return
        log.info("TTS stop received after %d audio frames", self._tts_audio_frames)
        # Keep capture alive while queued/ALSA audio drains so the user can
        # still interrupt the audible tail after the network TTS stop event.
        await self.player.stop()
        if self._state != self.SPEAKING:
            return
        if config.BARGE_IN_ENABLED:
            await self._stop_listening()
        if self._keep_listening and self.client and self.client.connected:
            await self._start_listening()
        else:
            self._set_state(self.IDLE)
            self._update_display(status="Connected", emoji="😄")

    async def _on_mcp(self, payload: dict):
        """Handle MCP tool call from server.

        The device acts as MCP SERVER; the gateway is the MCP CLIENT.
        We only respond to requests (with an id).  We must NOT send
        notifications/initialized back — that notification flows from
        client→server in MCP, and the gateway already sends it to us.
        Sending it back causes the gateway to forward it to
        parseOtherMessage where it triggers a spurious goodbye (no
        matching pending request, bridge is null).
        """
        rpc = payload.get("payload", {})
        method = rpc.get("method", "")
        if method == "initialize" and camera_tool_is_enabled():
            capabilities = rpc.get("params", {}).get("capabilities", {})
            vision = capabilities.get("vision", {})
            if not isinstance(vision, dict):
                vision = {}
            configure_vision(
                vision.get("url"),
                vision.get("token"),
                self.ota.device_id,
                self.ota.client_id,
            )
            log.info(
                "MCP capabilities received: %s",
                sorted(capabilities.keys()),
            )

        result = await self.mcp.handle(payload)
        if result:
            mcp_id, response = result
            await self.client.send_mcp_response(mcp_id, response)

            # Signal that MCP handshake is complete after tools/list response.
            # This unblocks the MQTT client's hello message — the gateway
            # needs our tool cache populated before we trigger bridge creation.
            if method == "tools/list" and hasattr(self.client, "mark_mcp_complete"):
                self.client.mark_mcp_complete()

    async def _on_iot(self, commands: list):
        """Handle IoT commands from server."""
        log.info("IoT commands: %s", commands)
        for cmd in commands:
            try:
                await self.thing_manager.invoke(cmd)
            except Exception as e:
                log.error("IoT command error: %s", e)
        # Send updated states back to server
        try:
            changed, states = await self.thing_manager.get_states(delta=True)
            if changed and self.client and self.client.connected:
                await self.client.send_iot_states(states)
        except Exception as e:
            log.error("IoT state update error: %s", e)

    # ==================== IoT Helpers ====================
    async def _send_iot_descriptors(self):
        """Send IoT thing descriptors and initial states to server."""
        if not self.client or not self.client.connected:
            return
        try:
            descriptors = self.thing_manager.get_descriptors()
            await self.client.send_iot_descriptors(descriptors)
            _, states = await self.thing_manager.get_states(delta=False)
            await self.client.send_iot_states(states)
        except Exception as e:
            log.error("send IoT descriptors error: %s", e)

    # ==================== Display Helpers ====================
    def _update_display(self, **kwargs):
        if self.display:
            self.display.update(**kwargs)

    async def _run_local_command_with_display(self, params: dict) -> dict:
        if isinstance(self.display, WhisplayPlusUI):
            display = self.display
            token = display.begin_command()

            def progress(text):
                display.update_command(token, text)

            try:
                return await run_local_command(params, output_callback=progress, include_output=True)
            except Exception as exc:
                progress(str(exc))
                progress(None)
                raise
        return await run_local_command(params, output_callback=self._update_terminal_progress)

    async def _check_command_with_display(self, params: dict) -> dict:
        result = await check_command(params)
        if isinstance(self.display, WhisplayPlusUI):
            return result
        tail = str(result.get("output_tail", "")).strip()
        status = str(result.get("status", ""))
        job_id = str(result.get("job_id", ""))
        self._update_terminal_progress(f"{status} {job_id}\n{tail}".strip())
        self._schedule_terminal_clear()
        return result

    async def _stop_command_with_display(self, params: dict) -> dict:
        result = await stop_command(params)
        if isinstance(self.display, WhisplayPlusUI):
            return result
        tail = str(result.get("output_tail", "")).strip()
        status = str(result.get("status", ""))
        job_id = str(result.get("job_id", ""))
        self._update_terminal_progress(f"{status} {job_id}\n{tail}".strip())
        self._schedule_terminal_clear()
        return result

    async def _fetch_webpage_with_display(self, params: dict) -> dict:
        try:
            return await fetch_webpage(params, progress_callback=self._update_terminal_progress)
        finally:
            self._schedule_terminal_clear()

    async def _web_search_with_display(self, params: dict) -> dict:
        try:
            return await web_search(params, progress_callback=self._update_terminal_progress)
        finally:
            self._schedule_terminal_clear()

    async def _capture_photo_with_display(self, params: dict):
        try:
            if self._pending_photo_for_next_input or params.get("use_selected_photo") is True:
                result = await analyze_selected_photo(
                    params,
                    progress_callback=self._update_terminal_progress,
                    photo_callback=self._show_camera_photo,
                )
                self._pending_photo_for_next_input = False
                self.mcp.update_description(
                    "self.camera.take_photo",
                    CAMERA_CAPTURE_DESCRIPTION,
                )
                return result
            return await capture_photo(
                params,
                progress_callback=self._update_terminal_progress,
                photo_callback=self._show_camera_photo,
            )
        finally:
            self._schedule_terminal_clear()

    def _show_camera_photo(self, image_path: str):
        if self.display:
            self.display.show_photo(image_path)

    def _update_terminal_progress(self, text: str | None):
        if isinstance(self.display, WhisplayPlusUI):
            return
        if text is None:
            self._schedule_terminal_clear()
            return
        if self._terminal_clear_task:
            self._terminal_clear_task.cancel()
            self._terminal_clear_task = None
        if self._terminal_shown_at is None:
            self._terminal_shown_at = asyncio.get_running_loop().time()
        self._update_display(terminal_text=text or "")

    def _schedule_terminal_clear(self):
        if self._terminal_clear_task:
            return
        if self._terminal_shown_at is None:
            self._update_display(terminal_text="")
            return
        self._terminal_clear_task = asyncio.create_task(self._clear_terminal_after_min_visible())

    async def _clear_terminal_after_min_visible(self):
        try:
            min_visible_sec = 1.0
            shown_at = self._terminal_shown_at
            if shown_at is not None:
                elapsed = asyncio.get_running_loop().time() - shown_at
                if elapsed < min_visible_sec:
                    await asyncio.sleep(min_visible_sec - elapsed)
            self._update_display(terminal_text="")
        finally:
            if self._terminal_clear_task is asyncio.current_task():
                self._terminal_shown_at = None
                self._terminal_clear_task = None

    async def _status_display_loop(self):
        """Periodically update battery / network status in the header."""
        while self._running:
            self._update_display(
                battery_level=self.battery.level,
                battery_color=self.battery.get_color(),
                wifi_signal_level=self.network.signal_level,
            )
            await asyncio.sleep(config.BATTERY_POLL_INTERVAL)

    # ==================== Wake Word Trigger ====================
    async def trigger_wake_word(self):
        """Called when wake word is detected. Same as button press."""
        if not self.client or not self.client.connected:
            return
        if self._state == self.SPEAKING:
            await self.player.abort()
            await self._stop_listening()
            self._keep_listening = True
            self._set_state(self.LISTENING)
            await self.client.send_abort()
            await self._start_listening()
            return
        if self._state == self.IDLE:
            self._keep_listening = True
            await self._start_listening()
