"""Luckfox Lyra Zero W platform detection and header mapping tests."""

import importlib.util
import os
import sys
import types
import unittest
from importlib.machinery import ModuleSpec
from pathlib import Path
from tempfile import TemporaryDirectory

# The board module imports spidev/gpiod at import time; stub them so platform
# helpers can be tested on a development machine.
for _module_name in ("spidev", "gpiod"):
    try:
        _missing = importlib.util.find_spec(_module_name) is None
    except ModuleNotFoundError:
        _missing = True
    if _missing and _module_name not in sys.modules:
        _stub = types.ModuleType(_module_name)
        _stub.__spec__ = ModuleSpec(_module_name, loader=None)
        sys.modules[_module_name] = _stub

from hardware.whisplay_board import (  # noqa: E402
    LUCKFOX_LYRA_ZERO_W_PIN_MAP,
    _detect_platform,
    _find_spi_device,
)

HAT_OUTPUT_PINS = (13, 7, 15, 22, 18, 16)
HAT_BUTTON_PIN = 11


class PlatformDetectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.model = self.root / "model"
        self.compatible = self.root / "compatible"

    def write_device_tree(self, model: str, compatible: str = ""):
        self.model.write_bytes(model.encode() + b"\0")
        self.compatible.write_bytes(compatible.encode())

    def test_luckfox_model_is_detected(self):
        self.write_device_tree("Luckfox Lyra Zero W")
        self.assertEqual(
            _detect_platform(str(self.model), str(self.compatible)),
            ("luckfox", "Luckfox Lyra Zero W"),
        )

    def test_luckfox_compatible_is_used_when_model_is_generic(self):
        self.write_device_tree(
            "Rockchip RK3506", "rockchip,rk3506g-demo\0luckfox,lyra-zero-w\0"
        )
        self.assertEqual(
            _detect_platform(str(self.model), str(self.compatible)),
            ("luckfox", "Luckfox Lyra Zero W"),
        )

    def test_raspberry_pi_detection_is_unchanged(self):
        self.write_device_tree("Raspberry Pi 5 Model B Rev 1.0")
        self.assertEqual(
            _detect_platform(str(self.model), str(self.compatible))[0], "rpi"
        )

    def test_unknown_board_is_reported(self):
        self.write_device_tree("Some Other Board")
        self.assertEqual(
            _detect_platform(str(self.model), str(self.compatible)),
            ("unknown", "Unknown"),
        )


class LuckfoxHeaderTests(unittest.TestCase):
    def test_pin_map_covers_the_hat_pins(self):
        for pin in HAT_OUTPUT_PINS + (HAT_BUTTON_PIN,):
            self.assertIn(pin, LUCKFOX_LYRA_ZERO_W_PIN_MAP)

    def test_pin_map_has_no_duplicate_gpio_lines(self):
        lines = list(LUCKFOX_LYRA_ZERO_W_PIN_MAP.values())
        self.assertEqual(len(lines), len(set(lines)))

    def test_known_header_pins_match_the_schematic(self):
        self.assertEqual(LUCKFOX_LYRA_ZERO_W_PIN_MAP[13], (0, 4))   # DC
        self.assertEqual(LUCKFOX_LYRA_ZERO_W_PIN_MAP[7], (0, 2))    # RST
        self.assertEqual(LUCKFOX_LYRA_ZERO_W_PIN_MAP[11], (0, 3))   # button
        self.assertEqual(LUCKFOX_LYRA_ZERO_W_PIN_MAP[15], (0, 5))   # backlight
        self.assertEqual(LUCKFOX_LYRA_ZERO_W_PIN_MAP[16], (0, 13))  # blue
        self.assertEqual(LUCKFOX_LYRA_ZERO_W_PIN_MAP[18], (0, 12))  # green
        self.assertEqual(LUCKFOX_LYRA_ZERO_W_PIN_MAP[22], (0, 11))  # red


class SpiDeviceResolverTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.class_dir = self.root / "class"
        self.class_dir.mkdir()

    def add_spidev(self, bus, chip_select, controller_spi="ff120000"):
        target = self.root / f"spi@{controller_spi}" / f"spidev@{chip_select}"
        target.mkdir(parents=True)
        entry = self.class_dir / f"spidev{bus}.{chip_select}" / "device"
        entry.mkdir(parents=True)
        os.symlink(os.path.relpath(target, entry), entry / "of_node")

    def test_resolves_dynamic_bus_number(self):
        self.add_spidev(1, 0)
        self.assertEqual(
            _find_spi_device("ff120000", 0, fallback_bus=9, sys_class_spidev=str(self.class_dir)),
            (1, 0),
        )

    def test_uses_fallback_when_controller_is_absent(self):
        self.add_spidev(1, 0)
        self.assertEqual(
            _find_spi_device("ff130000", 0, fallback_bus=0, sys_class_spidev=str(self.class_dir)),
            (0, 0),
        )


if __name__ == "__main__":
    unittest.main()
