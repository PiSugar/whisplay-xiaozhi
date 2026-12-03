"""Whisplay daemon event adaptation tests (button and Joy center switch)."""

import unittest

from hardware.whisplay_daemon import WhisplayDaemonProxy


class DaemonEventTests(unittest.TestCase):
    def setUp(self):
        self.proxy = WhisplayDaemonProxy(socket_path="/nonexistent")
        self.events = []
        self.proxy.on_button_press(lambda: self.events.append("press"))
        self.proxy.on_button_release(lambda: self.events.append("release"))

    def test_button_events_are_forwarded(self):
        self.proxy._handle_event({"event": "button_pressed"})
        self.assertTrue(self.proxy.button_pressed())
        self.proxy._handle_event({"event": "button_released"})
        self.assertFalse(self.proxy.button_pressed())
        self.assertEqual(self.events, ["press", "release"])

    def test_duplicate_button_events_are_ignored(self):
        self.proxy._handle_event({"event": "button_pressed"})
        self.proxy._handle_event({"event": "button_pressed"})
        self.proxy._handle_event({"event": "button_released"})
        self.proxy._handle_event({"event": "button_released"})
        self.assertEqual(self.events, ["press", "release"])

    def test_joy_center_switch_acts_as_the_talk_button(self):
        self.proxy._handle_event(
            {"event": "joystick_pressed", "payload": {"direction": "center"}}
        )
        self.proxy._handle_event(
            {"event": "joystick_released", "payload": {"direction": "center"}}
        )
        self.assertEqual(self.events, ["press", "release"])

    def test_other_joystick_directions_do_not_press_the_button(self):
        for direction in ("up", "down", "left", "right"):
            self.proxy._handle_event(
                {"event": "joystick_pressed", "payload": {"direction": direction}}
            )
            self.proxy._handle_event(
                {"event": "joystick_released", "payload": {"direction": direction}}
            )
        self.assertEqual(self.events, [])
        self.assertFalse(self.proxy.button_pressed())


if __name__ == "__main__":
    unittest.main()
