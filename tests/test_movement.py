"""Tests for anti-AFK movement gating, background input delivery and key release."""

import os
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from riot import RiotRequestError, RiotUnavailable  # noqa: E402
from vg_helpers import (  # noqa: E402
    MATCH_ID,
    BotHarness,
    FakeFocus,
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
        self.assertEqual(self.focus_helper.switches(), [])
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

    def test_movement_cycle_while_game_unfocused(self):
        self.prepare()
        t0 = self.enter_ingame()

        # The user is looking at another app (foreground hwnd 202) while
        # VALORANT (game hwnd 101) is in the background.
        self.focus_helper.foreground = 202
        self.bot._movement_tick(t0)

        # The key is delivered to VALORANT by briefly focusing it, then the
        # previously focused app is restored.
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(
            self.focus_helper.switches(),
            [("focus_window", 101), ("restore_window", 202)],
        )
        self.assertEqual(self.focus_helper.foreground, 202)
        self.assertEqual(self.bot._held_key, "w")
        self.assertEqual(self.bot._action_count, 1)
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

        # Still unfocused: the hold completes and the cycle keeps going.
        self.focus_helper.calls.clear()
        self.bot._movement_tick(t0 + 1.0)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.focus_helper.calls, [])

        self.bot._movement_tick(t0 + 2.0)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(
            self.focus_helper.switches(),
            [("focus_window", 101), ("restore_window", 202)],
        )

        self.bot._movement_tick(t0 + 2.5)
        self.assertEqual(len(self.keyboard.events), 2)

        self.bot._movement_tick(t0 + 3.0)
        self.assertEqual(
            self.keyboard.events,
            [("press", "w"), ("release", "w"), ("press", "w")],
        )
        self.assertEqual(self.bot._held_key, "w")
        self.assertEqual(self.focus_helper.foreground, 202)
        self.assertEqual(self.bot._action_count, 2)

    def test_no_focus_switch_when_game_already_focused(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.assertEqual(self.focus_helper.foreground, 101)

        self.bot._movement_tick(t0)
        self.bot._movement_tick(t0 + 2.0)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(self.focus_helper.switches(), [])
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

    def test_unfocused_key_is_skipped_when_focus_cannot_be_gained(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.focus_helper.foreground = 202
        self.focus_helper.focus_fails = True

        self.bot._movement_tick(t0)
        # No key is sent so it cannot land in the unrelated foreground app.
        self.assertEqual(self.keyboard.events, [])
        self.assertEqual(self.focus_helper.foreground, 202)
        self.assertEqual(self.bot._action_count, 0)
        self.assertIsNone(self.bot._held_key)
        self.assertEqual(self.bot._next_move_at, t0 + 1.0)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Anti-AFK paused: could not focus the VALORANT window"
                )
            ),
            1,
        )

        # Further failures do not spam the log.
        self.bot._movement_tick(t0 + 1.0)
        self.bot._movement_tick(t0 + 2.0)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Anti-AFK paused: could not focus the VALORANT window"
                )
            ),
            1,
        )

        # Once the window can be focused again, anti-AFK resumes.
        self.focus_helper.focus_fails = False
        self.bot._movement_tick(t0 + 3.0)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.bot._held_key, "w")
        self.assertEqual(self.bot._action_count, 1)
        self.assertEqual(self.focus_helper.foreground, 202)

    def test_focus_helper_exception_delivers_input_anyway(self):
        class BrokenFocus:
            def find_game_window(self):
                raise OSError("probe failed")

        res = self.spawn(focus_helper=BrokenFocus())
        res.client.presence = ingame_presence()
        res.client.core_match_id = MATCH_ID
        res.bot._poll_state(self.clock.now)
        res.bot._movement_tick(self.clock.now + 1.0)

        self.assertEqual(res.keyboard.events, [("press", "w")])
        self.assertEqual(
            res.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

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

        calls_before = list(self.focus_helper.calls)
        self.bot._movement_tick(t0 + 1.5)
        self.assertEqual(len(self.keyboard.events), 2)
        self.assertEqual(self.focus_helper.calls, calls_before)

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
        calls_before = list(self.focus_helper.calls)
        self.bot._movement_tick(t0 + 0.4)
        self.assertEqual(len(self.keyboard.events), 2)
        self.assertEqual(self.focus_helper.calls, calls_before)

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


class GameWindowFocusTests(unittest.TestCase):
    def test_helpers_fail_closed_without_windows_api(self):
        focus = valoguard.GameWindowFocus()
        focus._api = False
        self.assertIsNone(focus.find_game_window())
        self.assertIsNone(focus.foreground_window())
        self.assertFalse(focus.focus_window(123))
        self.assertFalse(focus.restore_window(123))

    def test_window_lookup_constants(self):
        focus = valoguard.GameWindowFocus()
        self.assertEqual(focus._process_name, "valorant-win64-shipping.exe")
        self.assertEqual(focus._window_title, "VALORANT")

    @unittest.skipUnless(os.name == "nt", "Windows window lookup")
    def test_windows_helpers_are_callable_and_safe(self):
        focus = valoguard.GameWindowFocus()
        game = focus.find_game_window()
        self.assertTrue(game is None or isinstance(game, int))
        foreground = focus.foreground_window()
        self.assertTrue(foreground is None or isinstance(foreground, int))
        self.assertFalse(focus.restore_window(None))
        self.assertFalse(focus.restore_window(0))


if __name__ == "__main__":
    unittest.main()
