"""Tests for anti-AFK movement gating, focus pause and key release."""

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from riot import RiotRequestError, RiotUnavailable  # noqa: E402
from vg_helpers import (  # noqa: E402
    MATCH_ID,
    BotHarness,
    FakeKeyboard,
    FakeWindow,
    FixedRng,
    ingame_presence,
    menus_presence,
    pregame_info,
    pregame_presence,
    presence,
)

import valoguard  # noqa: E402
from valoguard import ValoGuardBot  # noqa: E402


class MovementTests(BotHarness):
    def enter_ingame(self):
        self.client.presence = ingame_presence(queue_id="swiftplay")
        self.client.core_match_id = MATCH_ID
        self.poll()
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.assertTrue(self.bot._core_live_ok)
        return self.clock.now

    def test_no_movement_outside_live_match(self):
        self.prepare()

        # Lobby.
        self.client.presence = menus_presence()
        self.tick()
        self.assertEqual(self.bot._effective_state, "MENUS")

        # Agent select.
        self.client.presence = pregame_presence()
        self.client.pregame = pregame_info()
        self.tick()
        self.assertEqual(self.bot._effective_state, "PREGAME")

        # Presence INGAME but core-game has not confirmed a live match yet.
        self.client.presence = ingame_presence()
        self.client.core_match_id = None
        self.tick()
        self.assertEqual(self.bot._effective_state, "LOADING")

        # Core-game API failing is also not a live match.
        self.client.core_error = RiotRequestError(
            "unavailable", status=503, code="UNAVAILABLE", transient=True
        )
        self.tick()
        self.assertEqual(self.bot._effective_state, "LOADING")

        # Riot Client offline.
        self.client.presence_error = RiotUnavailable("closed")
        self.tick()
        self.assertEqual(self.bot._effective_state, "OFFLINE")

        self.assertEqual(self.keyboard.events, [])
        self.assertEqual(self.bot._action_count, 0)
        self.assertEqual(self.focus_calls, 0)
        self.assertEqual(self.rng.randrange_calls, [])

    def test_movement_cycle_press_hold_release_pause(self):
        self.prepare()
        t0 = self.enter_ingame()

        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.bot._held_key, "w")
        self.assertEqual(self.bot._held_release_at, t0 + 2.0)
        self.assertEqual(self.bot._action_count, 1)
        self.assertEqual(self.bot._action_log, self.bot._action_log)  # sanity
        self.assertRegex(self.log_text(), r"action: FORWARD -> 0")
        self.assertEqual(self.rng.randrange_calls, [5])
        self.assertEqual(self.window.scripts.count("on_action()"), 1)
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

        # Held for MOVE_HOLD_SECONDS.
        self.bot._movement_tick(t0 + 1.0)
        self.bot._movement_tick(t0 + 1.999)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.bot._held_key, "w")

        # Released at t0 + 2, then MOVE_PAUSE_SECONDS before the next press.
        self.bot._movement_tick(t0 + 2.0)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertIsNone(self.bot._held_key)
        self.assertEqual(self.bot._next_move_at, t0 + 3.0)

        self.bot._movement_tick(t0 + 2.5)
        self.assertEqual(len(self.keyboard.events), 2)

        self.bot._movement_tick(t0 + 3.0)
        self.assertEqual(
            self.keyboard.events,
            [("press", "w"), ("release", "w"), ("press", "w")],
        )
        self.assertEqual(self.bot._held_key, "w")
        self.assertEqual(self.bot._held_release_at, t0 + 5.0)
        self.assertEqual(self.bot._action_count, 2)
        self.assertEqual(self.window.scripts.count("on_action()"), 2)
        self.assertRegex(self.log_text(), r"action: FORWARD -> 1")

    def test_rng_selects_action_key(self):
        self.rng.index = 4  # MOVE_ACTIONS[4] == ("UP", "space")
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "space")])
        self.assertEqual(self.bot._held_key, "space")
        self.assertRegex(self.log_text(), r"action: UP -> 0")

    def test_focus_loss_pauses_and_releases_held_key(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "w")])

        self.focus = False
        self.bot._movement_tick(t0 + 0.2)
        self.assertTrue(self.bot._focus_paused)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(
            self.window.last_activity(),
            ("IN-GAME", "PAUSED - GAME NOT FOCUSED"),
        )
        self.assertIsNone(self.bot._held_key)
        self.assertEqual(self.bot._next_move_at, t0 + 1.2)

        # No new keys while unfocused, long after the pause would have ended.
        self.bot._movement_tick(t0 + 1.3)
        self.bot._movement_tick(t0 + 5.0)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(
            self.activity_count(
                self.window, ("IN-GAME", "PAUSED - GAME NOT FOCUSED")
            ),
            1,
        )

        # Refocusing resumes immediately and restores the active detail.
        self.focus = True
        self.bot._movement_tick(t0 + 5.1)
        self.assertFalse(self.bot._focus_paused)
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )
        self.assertEqual(
            self.keyboard.events,
            [("press", "w"), ("release", "w"), ("press", "w")],
        )
        self.assertEqual(self.bot._held_key, "w")
        self.assertGreater(self.focus_calls, 0)

    def test_focus_lost_before_first_press_never_presses(self):
        self.prepare()
        self.focus = False
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)

        self.assertEqual(self.keyboard.events, [])
        self.assertTrue(self.bot._focus_paused)
        self.assertEqual(
            self.window.last_activity(),
            ("IN-GAME", "PAUSED - GAME NOT FOCUSED"),
        )
        self.assertEqual(self.bot._action_count, 0)

    def test_focus_checker_exception_fails_open(self):
        def broken_checker():
            raise OSError("probe failed")

        res = self.spawn(focus_checker=broken_checker)
        res.client.presence = ingame_presence()
        res.client.core_match_id = MATCH_ID
        res.bot._poll_state(self.clock.now)
        res.bot._movement_tick(self.clock.now + 1.0)

        self.assertEqual(res.keyboard.events, [("press", "w")])
        self.assertFalse(res.bot._focus_paused)
        self.assertEqual(
            res.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

    def test_focus_checker_not_called_when_not_live(self):
        self.prepare()
        self.client.presence = menus_presence()
        self.bot._tick(1000.0)
        self.assertEqual(self.focus_calls, 0)
        self.enter_ingame()
        # The poll that entered INGAME ran BEFORE core-game was confirmed, so
        # the focus probe has still not been consulted.
        self.assertEqual(self.focus_calls, 0)

    def test_core_probe_error_releases_key_and_blocks_until_recovered(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "w")])

        self.client.core_error = RiotRequestError(
            "api down", status=503, code="UNAVAILABLE", transient=True
        )
        self.bot._tick(t0 + 1.0)
        # Movement tick ran before the failed probe; the key is still held.
        self.assertEqual(self.bot._held_key, "w")
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.assertFalse(self.bot._core_live_ok)
        self.assertEqual(
            self.window.last_activity(),
            ("IN-GAME", "RECONNECTING TO RIOT API"),
        )

        self.bot._movement_tick(t0 + 1.1)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertIsNone(self.bot._held_key)
        self.assertEqual(self.bot._next_move_at, t0 + 2.1)

        calls_before = self.focus_calls
        self.bot._movement_tick(t0 + 1.5)
        self.assertEqual(len(self.keyboard.events), 2)
        self.assertEqual(self.focus_calls, calls_before)

        # Recovery: core-game live again, movement resumes.
        self.client.core_error = None
        self.client.core_match_id = MATCH_ID
        self.bot._tick(t0 + 2.2)
        self.assertTrue(self.bot._core_live_ok)
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )
        self.bot._movement_tick(t0 + 2.3)
        self.assertEqual(
            self.keyboard.events,
            [("press", "w"), ("release", "w"), ("press", "w")],
        )

    def test_match_end_404_pauses_movement_and_releases_key(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)

        self.client.core_match_id = None
        self.bot._poll_state(t0 + 0.1)
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.assertFalse(self.bot._core_live_ok)
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "CHECKING MATCH STATE")
        )
        # Poll does not send keys; the held key is still down until next tick.
        self.assertEqual(self.keyboard.events, [("press", "w")])

        self.bot._movement_tick(t0 + 0.2)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertIsNone(self.bot._held_key)

        self.bot._poll_state(t0 + 0.3)
        self.assertEqual(self.bot._effective_state, "POSTGAME")
        self.assertEqual(
            self.window.last_activity(), ("POST-GAME", "AUTO-REQUEUE OFF")
        )
        calls_before = self.focus_calls
        self.bot._movement_tick(t0 + 0.4)
        self.assertEqual(len(self.keyboard.events), 2)
        self.assertEqual(self.focus_calls, calls_before)

    def test_transition_to_menus_releases_held_key(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)

        self.client.presence = menus_presence()
        self.bot._poll_state(t0 + 0.5)
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.bot._movement_tick(t0 + 0.6)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertIsNone(self.bot._held_key)

    def test_missing_keyboard_reports_input_error_once(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._keyboard = None

        self.bot._movement_tick(t0)
        self.assertIsNone(self.bot._held_key)
        self.assertEqual(self.bot._movement_error_detail, "ANTI-AFK INPUT ERROR")
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK INPUT ERROR")
        )
        self.assertEqual(self.bot._next_move_at, t0 + 2.0)

        self.bot._movement_tick(t0 + 1.0)
        self.assertEqual(self.bot._action_count, 0)

        self.bot._movement_tick(t0 + 2.0)  # retries and fails again
        self.assertEqual(self.bot._action_count, 0)
        lines = self.log_lines_matching("Anti-AFK keyboard input failed:")
        self.assertEqual(len(lines), 1)
        self.assertIn("the 'keyboard' package is not available", lines[0])
        self.assertEqual(self.bot._movement_error_detail, "ANTI-AFK INPUT ERROR")
        self.assertEqual(
            self.activity_count(
                self.window, ("IN-GAME", "ANTI-AFK INPUT ERROR")
            ),
            1,
        )

    def test_release_failure_reports_input_error_and_recovers(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "w")])

        self.keyboard.release_error = RuntimeError("release failed")
        self.bot._movement_tick(t0 + 2.0)
        self.assertIsNone(self.bot._held_key)
        self.assertEqual(self.bot._movement_error_detail, "ANTI-AFK INPUT ERROR")
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK INPUT ERROR")
        )
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(
            len(self.log_lines_matching("Anti-AFK keyboard input failed:")), 1
        )

        self.keyboard.release_error = None
        self.bot._movement_tick(t0 + 3.0)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("press", "w")]
        )
        self.assertEqual(self.bot._held_key, "w")

    def test_stop_releases_held_key_immediately(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.bot._held_key, "w")

        self.bot.stop()
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertIsNone(self.bot._held_key)
        self.assertTrue(self.bot._stop_requested)
        self.assertNotIn("stopBot()", self.window.scripts)

    def test_stop_releases_held_key_even_when_worker_join_times_out(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)

        blocker = threading.Thread(target=time.sleep, args=(0.5,))
        blocker.start()
        self.addCleanup(blocker.join, 2.0)
        self.bot._thread = blocker
        started = time.monotonic()
        self.bot.stop(wait=True, timeout=0.05)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.4)
        self.assertTrue(blocker.is_alive())
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertIsNone(self.bot._held_key)


class FocusProbeTests(unittest.TestCase):
    def test_default_focus_checker_logic(self):
        cases = {
            "valorant-win64-shipping.exe": True,
            "chrome.exe": False,
            "": False,
            None: True,  # unknown foreground process -> fail open
        }
        for process_name, expected in cases.items():
            with self.subTest(process_name=process_name):
                with mock.patch.object(
                    valoguard, "_focused_process_name", return_value=process_name
                ):
                    self.assertIs(valoguard.default_focus_checker(), expected)

    @unittest.skipUnless(os.name == "nt", "Windows foreground probe")
    def test_focused_process_name_helpers(self):
        original_probe = valoguard._focus_probe
        original_failed = valoguard._focus_probe_failed
        self.addCleanup(setattr, valoguard, "_focus_probe", original_probe)
        self.addCleanup(
            setattr, valoguard, "_focus_probe_failed", original_failed
        )

        valoguard._focus_probe = lambda: "valorant-win64-shipping.exe"
        valoguard._focus_probe_failed = False
        self.assertEqual(
            valoguard._focused_process_name(), "valorant-win64-shipping.exe"
        )

        valoguard._focus_probe = None
        valoguard._focus_probe_failed = True
        self.assertIsNone(valoguard._focused_process_name())

        # A failure while building the probe is cached and fails open.
        valoguard._focus_probe = None
        valoguard._focus_probe_failed = False
        with mock.patch.object(
            valoguard,
            "_build_windows_focus_probe",
            side_effect=OSError("no user32"),
        ):
            self.assertIsNone(valoguard._focused_process_name())
        self.assertTrue(valoguard._focus_probe_failed)

    @unittest.skipUnless(os.name == "nt", "Windows foreground probe")
    def test_windows_focus_probe_is_callable_and_safe(self):
        probe = valoguard._build_windows_focus_probe()
        self.assertTrue(callable(probe))
        name = probe()
        self.assertTrue(name is None or isinstance(name, str))
        if name:
            self.assertEqual(name, name.lower())
        # The public checker must never raise on a live desktop.
        self.assertIsInstance(valoguard.default_focus_checker(), bool)


if __name__ == "__main__":
    unittest.main()
