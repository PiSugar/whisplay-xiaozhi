"""Raspberry Pi platform selection must stay unchanged by the Luckfox port."""

import importlib.util
import sys
import types
import unittest
from contextlib import ExitStack
from importlib.machinery import ModuleSpec
from unittest.mock import patch

# The board module imports spidev/gpiod at import time; stub them on a host
# without the Raspberry Pi libraries.
for _module_name in ("spidev", "gpiod"):
    try:
        _missing = importlib.util.find_spec(_module_name) is None
    except ModuleNotFoundError:
        _missing = True
    if _missing and _module_name not in sys.modules:
        _stub = types.ModuleType(_module_name)
        _stub.__spec__ = ModuleSpec(_module_name, loader=None)
        sys.modules[_module_name] = _stub

from hardware import whisplay_board as board  # noqa: E402


def _make_board(model: str):
    """Build a board instance without touching GPIO, SPI, or the panel."""
    hardware_calls = (
        "_init_gpio",
        "_init_spi",
        "_detect_hardware_version",
        "_detect_wm8960",
        "set_backlight",
        "_reset_lcd",
        "_init_display",
        "fill_screen",
    )
    with ExitStack() as stack:
        for name in hardware_calls:
            stack.enter_context(patch.object(board.WhisplayBoard, name))
        stack.enter_context(patch.object(board, "PLATFORM", "rpi"))
        stack.enter_context(patch.object(board, "PLATFORM_MODEL", model))
        return board.WhisplayBoard()


class RaspberryPiPlatformTests(unittest.TestCase):
    def test_pi_zero_2w_keeps_gpiochip0_and_spi0(self):
        instance = _make_board("Raspberry Pi Zero 2 W Rev 1.0")
        self.assertEqual(instance.platform, "rpi")
        self.assertEqual((instance._spi_bus, instance._spi_cs, instance._spi_speed),
                         (0, 0, 100_000_000))
        self.assertEqual(instance._pin_map[13], (0, 27))   # DC
        self.assertEqual(instance._pin_map[11], (0, 17))   # button
        self.assertEqual(instance._pin_map[7], (0, 4))     # reset

    def test_pi_5_keeps_gpiochip4(self):
        instance = _make_board("Raspberry Pi 5 Model B Rev 1.0")
        self.assertEqual(instance.platform, "rpi")
        self.assertEqual(instance._pin_map[13], (4, 27))
        self.assertEqual(instance._pin_map[11], (4, 17))

    def test_luckfox_detection_is_not_selected_for_raspberry_pi(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        root = Path(self.enterContext(TemporaryDirectory()))
        model = root / "model"
        compatible = root / "compatible"
        model.write_bytes(b"Raspberry Pi 4 Model B Rev 1.5\0")
        compatible.write_bytes(b"raspberrypi,4-model-b\0brcm,bcm2711\0")
        self.assertEqual(
            board._detect_platform(str(model), str(compatible)),
            ("rpi", "Raspberry Pi 4 Model B Rev 1.5"),
        )


if __name__ == "__main__":
    unittest.main()
