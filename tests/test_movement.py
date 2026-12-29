"""Tests for anti-AFK movement gating, burst delivery and focus handling."""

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

# FixedRng(index=0) yields: action 0 (FORWARD), turn sign -, 400 counts left,
# pause jitter 0 (6 seconds).
DEFAULT_TURN = (-valoguard.MOVE_TURN_MIN_COUNTS, 0)
DEFAULT_PAUSE = valoguard.MOVE_PAUSE_SECONDS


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
        self.assertEqual(self.mouse.moves, [])
        self.assertEqual(self.rng.randrange_calls, [])

    def test_movement_burst_press_hold_release_pause(self):
        self.prepare()
        t0 = self.enter_ingame()

        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.bot._held_keys, ["w"])
        self.assertEqual(self.bot._held_release_at, t0 + 2.0)
        self.assertEqual(self.bot._action_count, 1)
        self.assertRegex(self.log_text(), r"action: FORWARD -> 0")
        self.assertEqual(self.rng.randrange_calls, [6, 2, 1401])
        self.assertEqual(self.mouse.moves, [DEFAULT_TURN])
        self.assertEqual(self.window.scripts.count("on_action()"), 1)
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

        # Held for MOVE_HOLD_SECONDS.
        self.bot._movement_tick(t0 + 1.0)
        self.bot._movement_tick(t0 + 1.999)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.bot._held_keys, ["w"])

        # Released at t0 + 2, then a jittered pause before the next burst.
        self.bot._movement_tick(t0 + 2.0)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(self.bot._held_keys, [])
        self.assertEqual(self.bot._next_move_at, t0 + 2.0 + DEFAULT_PAUSE)
        self.assertEqual(self.rng.randrange_calls, [6, 2, 1401, 5])

        self.bot._movement_tick(t0 + 5.0)
        self.bot._movement_tick(t0 + 2.0 + DEFAULT_PAUSE - 0.001)
        self.assertEqual(len(self.keyboard.events), 2)

        self.bot._movement_tick(t0 + 2.0 + DEFAULT_PAUSE)
        self.assertEqual(
            self.keyboard.events,
            [("press", "w"), ("release", "w"), ("press", "w")],
        )
        self.assertEqual(self.bot._held_keys, ["w"])
        self.assertEqual(self.bot._held_release_at, t0 + 4.0 + DEFAULT_PAUSE)
        self.assertEqual(self.bot._action_count, 2)
        self.assertEqual(self.window.scripts.count("on_action()"), 2)
        self.assertRegex(self.log_text(), r"action: FORWARD -> 1")

    def test_rng_selects_action_key_and_turn_direction(self):
        self.rng.index = 4  # MOVE_ACTIONS[4] == ("LEFT", ("a",))
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "a")])
        self.assertEqual(self.bot._held_keys, ["a"])
        self.assertEqual(self.mouse.moves, [(-404, 0)])
        self.assertRegex(self.log_text(), r"action: LEFT -> 0")

    def test_burst_turns_camera_and_uses_diagonal_combo(self):
        self.rng.index = 1  # ("FORWARD + LEFT", ("w", "a")), positive turn
        self.prepare()
        t0 = self.enter_ingame()

        self.bot._movement_tick(t0)
        self.assertEqual(self.mouse.moves, [(401, 0)])
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("press", "a")]
        )
        self.assertEqual(self.bot._held_keys, ["w", "a"])
        self.assertRegex(self.log_text(), r"action: FORWARD \+ LEFT -> 0")

        self.bot._movement_tick(t0 + 2.0)
        # Keys are released in reverse order and the pause jitter is 1s.
        self.assertEqual(
            self.keyboard.events,
            [
                ("press", "w"),
                ("press", "a"),
                ("release", "a"),
                ("release", "w"),
            ],
        )
        self.assertEqual(self.bot._next_move_at, t0 + 2.0 + 7.0)

    def test_mouse_failure_does_not_break_movement(self):
        self.mouse.error = RuntimeError("mouse input failed")
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.bot._held_keys, ["w"])
        self.assertIsNone(self.bot._movement_error_detail)

    def test_movement_cycle_while_game_unfocused(self):
        self.prepare()
        t0 = self.enter_ingame()

        # The user is looking at another app (foreground hwnd 202) while
        # VALORANT (game hwnd 101) is in the background.
        self.focus_helper.foreground = 202
        self.bot._movement_tick(t0)

        # VALORANT is focused for the whole burst so the held key actually
        # moves the character; the user's window is restored on release.
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(
            self.focus_helper.switches(), [("focus_window", 101)]
        )
        self.assertEqual(self.focus_helper.foreground, 101)
        self.assertEqual(self.bot._held_keys, ["w"])
        self.assertEqual(self.bot._action_count, 1)
        self.assertEqual(self.mouse.moves, [DEFAULT_TURN])
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

        # Still focused; the hold does not touch focus again.
        self.focus_helper.calls.clear()
        self.bot._movement_tick(t0 + 1.0)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.focus_helper.calls, [])
        self.assertEqual(self.focus_helper.foreground, 101)

        self.bot._movement_tick(t0 + 2.0)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(
            self.focus_helper.switches(), [("restore_window", 202)]
        )
        self.assertEqual(self.focus_helper.foreground, 202)

        # The user gets their window back for the whole pause.
        self.bot._movement_tick(t0 + 5.0)
        self.assertEqual(len(self.keyboard.events), 2)

        self.bot._movement_tick(t0 + 2.0 + DEFAULT_PAUSE)
        self.assertEqual(
            self.keyboard.events,
            [("press", "w"), ("release", "w"), ("press", "w")],
        )
        self.assertEqual(self.bot._held_keys, ["w"])
        self.assertEqual(self.focus_helper.foreground, 101)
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
        self.assertEqual(self.focus_helper.foreground, 101)
        self.assertEqual(self.mouse.moves, [DEFAULT_TURN])
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

    def test_unfocused_burst_is_skipped_when_focus_cannot_be_gained(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.focus_helper.foreground = 202
        self.focus_helper.focus_fails = True

        self.bot._movement_tick(t0)
        # No key or mouse motion is sent so nothing lands in the other app.
        self.assertEqual(self.keyboard.events, [])
        self.assertEqual(self.mouse.moves, [])
        self.assertEqual(self.focus_helper.foreground, 202)
        self.assertEqual(self.bot._action_count, 0)
        self.assertEqual(self.bot._held_keys, [])
        self.assertEqual(
            self.bot._next_move_at, t0 + valoguard.MOVE_FOCUS_RETRY_SECONDS
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Anti-AFK paused: could not focus the VALORANT window"
                )
            ),
            1,
        )

        # Further failures retry but do not spam the log.
        calls_after_first = len(self.focus_helper.calls)
        self.bot._movement_tick(t0 + 1.0)
        self.assertEqual(len(self.focus_helper.calls), calls_after_first)
        self.assertEqual(self.keyboard.events, [])
        self.bot._movement_tick(
            t0 + valoguard.MOVE_FOCUS_RETRY_SECONDS
        )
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
        resume_at = t0 + 2 * valoguard.MOVE_FOCUS_RETRY_SECONDS
        self.bot._movement_tick(resume_at)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.bot._held_keys, ["w"])
        self.assertEqual(self.bot._action_count, 1)
        self.assertEqual(self.focus_helper.foreground, 101)
        self.assertEqual(self.mouse.moves, [DEFAULT_TURN])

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
        # Without a located game window relative mouse motion is skipped.
        self.assertEqual(res.mouse.moves, [])
        self.assertEqual(
            res.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

    def test_combo_press_failure_rolls_back_and_restores_focus(self):
        class FailSecondPress(FakeKeyboard):
            def __init__(self):
                super().__init__()
                self.press_count = 0

            def press(self, key):
                self.press_count += 1
                if self.press_count == 2:
                    raise RuntimeError("press failed")
                super().press(key)

        keyboard = FailSecondPress()
        res = self.spawn(keyboard=keyboard, rng=FixedRng(index=1))
        res.focus_helper.foreground = 202
        res.client.presence = ingame_presence()
        res.client.core_match_id = MATCH_ID
        res.bot._poll_state(self.clock.now)
        t0 = self.clock.now
        res.bot._movement_tick(t0)

        # First key rolled back, focus restored, error recorded, retry later.
        self.assertEqual(res.keyboard.events, [("press", "w"), ("release", "w")])
        self.assertEqual(res.bot._held_keys, [])
        self.assertEqual(res.focus_helper.foreground, 202)
        self.assertEqual(
            res.focus_helper.switches(),
            [("focus_window", 101), ("restore_window", 202)],
        )
        self.assertEqual(res.bot._movement_error_detail, "ANTI-AFK INPUT ERROR")
        self.assertEqual(res.bot._action_count, 0)
        self.assertEqual(
            res.bot._next_move_at, t0 + valoguard.MOVE_ERROR_RETRY_SECONDS
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Anti-AFK keyboard input failed:", res.log_dir
                )
            ),
            1,
        )

        # Next attempt with a working keyboard clears the error.
        res.bot._keyboard = FakeKeyboard()
        res.bot._movement_tick(t0 + valoguard.MOVE_ERROR_RETRY_SECONDS)
        self.assertEqual(res.bot._held_keys, ["w", "a"])
        self.assertIsNone(res.bot._movement_error_detail)
        self.assertEqual(res.bot._action_count, 1)

    def test_core_probe_error_keeps_anti_afk_running(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(self.bot._held_keys, ["w"])

        self.client.core_error = RiotRequestError(
            "api down", status=503, code="UNAVAILABLE", transient=True
        )
        self.bot._tick(t0 + 1.0)
        # The transient API failure must not pause or release the burst.
        self.assertEqual(self.bot._held_keys, ["w"])
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.assertTrue(self.bot._core_live_ok)
        self.assertTrue(self.bot._core_probe_retrying)
        self.assertEqual(
            self.window.last_activity(),
            ("IN-GAME", "ANTI-AFK ACTIVE - API RETRYING"),
        )

        # Release happens on schedule while the API is still failing.
        self.bot._tick(t0 + 2.0)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(self.bot._held_keys, [])
        self.assertEqual(self.bot._next_move_at, t0 + 2.0 + DEFAULT_PAUSE)

        # The next burst still runs while the API is retrying.
        self.bot._tick(t0 + 2.0 + DEFAULT_PAUSE)
        self.assertEqual(
            self.keyboard.events,
            [("press", "w"), ("release", "w"), ("press", "w")],
        )
        self.assertEqual(self.bot._held_keys, ["w"])

        # Recovery clears the retrying state and restores the normal label.
        self.client.core_error = None
        self.client.core_match_id = MATCH_ID
        self.bot._poll_state(t0 + 3.0 + DEFAULT_PAUSE)
        self.assertTrue(self.bot._core_live_ok)
        self.assertFalse(self.bot._core_probe_retrying)
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

    def test_core_probe_error_after_404_confirmation_does_not_resume(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)

        # First 404: pause while confirming match end.
        self.client.core_match_id = None
        self.bot._poll_state(t0 + 0.1)
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.assertFalse(self.bot._core_live_ok)
        self.assertFalse(self.bot._core_probe_retrying)

        # Now the probe starts failing instead of returning 404. Since the
        # match is not confirmed live, keys stay off.
        self.client.core_error = RiotRequestError(
            "api down", status=503, code="UNAVAILABLE", transient=True
        )
        self.bot._poll_state(t0 + 1.1)
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.assertFalse(self.bot._core_live_ok)
        self.assertFalse(self.bot._core_probe_retrying)
        self.bot._movement_tick(t0 + 1.2)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(self.bot._held_keys, [])
        self.assertEqual(
            self.window.last_activity(),
            ("IN-GAME", "RECONNECTING TO RIOT API"),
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
        self.assertEqual(self.bot._held_keys, [])

        self.bot._poll_state(t0 + 0.3)
        self.assertEqual(self.bot._effective_state, "POSTGAME")
        self.assertEqual(
            self.window.last_activity(), ("POST-GAME", "AUTO-REQUEUE OFF")
        )
        calls_before = list(self.focus_helper.calls)
        self.bot._movement_tick(t0 + 0.4)
        self.assertEqual(len(self.keyboard.events), 2)
        self.assertEqual(self.focus_helper.calls, calls_before)

    def test_transition_to_menus_releases_held_keys(self):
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
        self.assertEqual(self.bot._held_keys, [])
        self.assertEqual(self.bot._next_move_at, t0 + 0.6 + DEFAULT_PAUSE)

    def test_missing_keyboard_reports_input_error_once(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._keyboard = None

        self.bot._movement_tick(t0)
        self.assertEqual(self.bot._held_keys, [])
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
        # Failed bursts must not move the mouse or steal focus.
        self.assertEqual(self.mouse.moves, [])
        self.assertEqual(self.focus_helper.switches(), [])

    def test_release_failure_reports_input_error_and_recovers(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.keyboard.events, [("press", "w")])

        self.keyboard.release_error = RuntimeError("release failed")
        self.bot._movement_tick(t0 + 2.0)
        self.assertEqual(self.bot._held_keys, [])
        self.assertEqual(self.bot._movement_error_detail, "ANTI-AFK INPUT ERROR")
        self.assertEqual(
            self.window.last_activity(), ("IN-GAME", "ANTI-AFK INPUT ERROR")
        )
        self.assertEqual(self.keyboard.events, [("press", "w")])
        self.assertEqual(
            len(self.log_lines_matching("Anti-AFK keyboard input failed:")), 1
        )
        self.assertEqual(self.bot._next_move_at, t0 + 2.0 + DEFAULT_PAUSE)

        self.keyboard.release_error = None
        self.bot._movement_tick(t0 + 2.0 + DEFAULT_PAUSE)
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("press", "w")]
        )
        self.assertEqual(self.bot._held_keys, ["w"])
        self.assertIsNone(self.bot._movement_error_detail)

    def test_stop_releases_held_keys_immediately(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.bot._movement_tick(t0)
        self.assertEqual(self.bot._held_keys, ["w"])

        self.bot.stop()
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(self.bot._held_keys, [])
        self.assertTrue(self.bot._stop_requested)
        self.assertNotIn("stopBot()", self.window.scripts)

    def test_stop_restores_previous_window_after_background_burst(self):
        self.prepare()
        t0 = self.enter_ingame()
        self.focus_helper.foreground = 202
        self.bot._movement_tick(t0)
        self.assertEqual(self.focus_helper.foreground, 101)

        self.bot.stop()
        self.assertEqual(
            self.keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(self.bot._held_keys, [])
        self.assertEqual(
            self.focus_helper.switches(),
            [("focus_window", 101), ("restore_window", 202)],
        )
        self.assertEqual(self.focus_helper.foreground, 202)

    def test_stop_releases_held_keys_even_when_worker_join_times_out(self):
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
        self.assertEqual(self.bot._held_keys, [])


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

    def test_mouse_controller_fails_closed_without_windows_api(self):
        mouse = valoguard.MouseController()
        mouse._loaded = True
        mouse._mouse_event = None
        self.assertFalse(mouse.move_relative(100, 0))

    def test_restore_window_uses_attach_thread_input_fallback(self):
        class FakeUser32:
            def __init__(self):
                self.foreground = 101
                self.attached = False
                self.calls = []
                self.iconic = False

            def IsWindow(self, hwnd):
                return hwnd in (101, 202)

            def IsIconic(self, hwnd):
                return bool(self.iconic)

            def GetForegroundWindow(self):
                return self.foreground

            def SetForegroundWindow(self, hwnd):
                self.calls.append(("SetForegroundWindow", hwnd))
                if hwnd == self.foreground:
                    return True
                if self.attached:
                    self.foreground = hwnd
                    return True
                return False

            def GetWindowThreadProcessId(self, hwnd, _out):
                return {101: 300, 202: 200}.get(hwnd, 0)

            def AttachThreadInput(self, _current, target, attach):
                self.calls.append(("AttachThreadInput", target, attach))
                self.attached = bool(attach)
                return True

            def BringWindowToTop(self, hwnd):
                self.calls.append(("BringWindowToTop", hwnd))
                return True

            def ShowWindow(self, hwnd, command):
                self.calls.append(("ShowWindow", hwnd, command))
                self.iconic = False
                return True

        class FakeKernel32:
            def GetCurrentThreadId(self):
                return 999

        user32 = FakeUser32()
        focus = valoguard.GameWindowFocus()
        focus._api = (user32, FakeKernel32(), None, None)
        focus._FOCUS_WAIT_SECONDS = 0.01

        # Restoring the user's window also uses the AttachThreadInput fallback
        # and waits briefly for Windows to apply the foreground change.
        self.assertTrue(focus.restore_window(202))
        self.assertEqual(user32.foreground, 202)
        self.assertIn(("AttachThreadInput", 200, True), user32.calls)
        self.assertIn(("AttachThreadInput", 200, False), user32.calls)
        self.assertIn(("BringWindowToTop", 202), user32.calls)

        # Focusing VALORANT does the same, and restores an iconic window.
        user32.foreground = 202
        user32.iconic = True
        self.assertTrue(focus.focus_window(101))
        self.assertEqual(user32.foreground, 101)
        self.assertIn(("ShowWindow", 101, 9), user32.calls)
        self.assertIn(("AttachThreadInput", 300, True), user32.calls)

        # An iconic previous window is left minimized.
        user32.foreground = 101
        user32.iconic = True
        self.assertFalse(focus.restore_window(202))
        self.assertEqual(user32.foreground, 101)

        # Already-foreground windows are a no-op.
        self.assertFalse(focus.restore_window(101))
        self.assertTrue(focus.focus_window(101))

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
