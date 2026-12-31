"""Tests for the ValoGuard bot state machine, auto-requeue and agent locking."""

import random
import re
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from riot import RiotRequestError, RiotUnavailable  # noqa: E402
from settings import SettingsStore  # noqa: E402
from vg_helpers import (  # noqa: E402
    AGENT_CHAMBER,
    AGENT_HUSH,
    AGENT_JETT,
    AGENT_RAZE,
    CHAMBER,
    HUSH,
    JETT,
    MATCH_ID,
    PARTY_ID,
    RAZE,
    BotHarness,
    Clock,
    FakeClient,
    FakeKeyboard,
    FakeWindow,
    FixedRng,
    ingame_presence,
    make_mmr,
    make_party,
    menus_presence,
    pregame_info,
    pregame_presence,
    presence,
)

import valoguard  # noqa: E402
from valoguard import ValoGuardBot  # noqa: E402


def wait_until(predicate, timeout=3.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class LifecycleTests(BotHarness):
    def test_start_async_runs_and_stops_cleanly(self):
        self.client.presence_error = RiotUnavailable("Riot Client not running")
        bot = self.make_bot(clock=time.monotonic, sleeper=time.sleep)

        self.assertTrue(bot.start_async())
        thread = bot._thread
        self.assertTrue(wait_until(lambda: "ValoGuard started" in self.log_text()))
        self.assertTrue(thread.is_alive())
        self.assertTrue(bot.running)
        # A second start while active is rejected.
        self.assertFalse(bot.start_async())

        bot.stop(wait=True, timeout=2.0)
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertFalse(bot.running)
        self.assertIsNone(bot._thread)
        log = self.log_text()
        self.assertIn("ValoGuard stopped", log)
        self.assertNotIn("auto-stopped", log)
        # A user-requested stop must not send the worker into stopBot().
        self.assertNotIn("stopBot()", self.window.scripts)

        # The bot can be started again after stopping.
        self.assertTrue(bot.start_async())
        second = bot._thread
        self.assertTrue(
            wait_until(
                lambda: self.log_text().count("ValoGuard started") >= 2
            )
        )
        self.assertTrue(second.is_alive())
        bot.stop(wait=True, timeout=2.0)
        second.join(2.0)
        self.assertFalse(second.is_alive())
        self.assertIsNone(bot._thread)
        self.assertTrue(self.log_text().count("ValoGuard stopped") >= 2)

    def test_stop_before_start_does_not_block_next_start(self):
        # Fixed race: a stop() issued while idle must not make the next
        # start_async() exit immediately.
        bot = self.make_bot(clock=time.monotonic, sleeper=time.sleep)
        bot.stop()
        self.assertTrue(bot._stop_requested)
        self.assertTrue(bot.start_async())
        thread = bot._thread
        self.assertTrue(wait_until(lambda: "ValoGuard started" in self.log_text()))
        self.assertTrue(thread.is_alive())
        bot.stop(wait=True, timeout=2.0)
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertIn("ValoGuard stopped", self.log_text())

    def test_auto_stop_after_run_seconds_emits_stopbot(self):
        def sleeper(seconds):
            self.clock.advance(valoguard.RUN_SECONDS + 500)

        bot = self.make_bot(sleeper=sleeper)
        bot.run()

        self.assertFalse(bot.running)
        log = self.log_text()
        self.assertIn("ValoGuard auto-stopped after 80 minutes", log)
        self.assertIn("ValoGuard stopped", log)
        self.assertEqual(self.window.scripts[-1], "stopBot()")
        self.assertNotIn(
            "ValoGuard stopped unexpectedly", log
        )

    def test_client_factory_failure_emits_stopbot_and_logs(self):
        def broken_factory():
            raise RuntimeError("boom")

        bot = self.make_bot(client_factory=broken_factory)
        bot.run()

        self.assertFalse(bot.running)
        self.assertIsNone(bot._thread)
        self.assertIn(
            "ValoGuard stopped unexpectedly: RuntimeError('boom')", self.log_text()
        )
        self.assertEqual(self.window.scripts, ["stopBot()"])

    def test_unexpected_tick_error_is_logged_once_and_loop_continues(self):
        bot = self.make_bot()
        calls = {"n": 0}

        def boom(now):
            calls["n"] += 1
            raise ValueError("boom")

        def sleeper(seconds):
            if calls["n"] >= 3:
                bot._stop_requested = True

        bot._tick = boom
        bot._sleeper = sleeper
        bot.run()

        self.assertEqual(calls["n"], 3)
        lines = self.log_lines_matching("Unexpected error while running: ValueError: boom")
        self.assertEqual(len(lines), 1)
        self.assertIn("ValoGuard stopped", self.log_text())
        self.assertNotIn("stopBot()", self.window.scripts)

    def test_tick_respects_poll_interval_and_offline_retry(self):
        bot = self.prepare()
        self.client.presence = presence("OFFLINE")

        bot._tick(1000.0)
        self.assertEqual(len(self.client.calls_named("get_presence")), 1)
        self.assertEqual(bot._effective_state, "OFFLINE")

        bot._tick(1000.5)
        bot._tick(1002.9)
        self.assertEqual(len(self.client.calls_named("get_presence")), 1)

        bot._tick(1003.0)  # OFFLINE_RETRY_SECONDS (3.0) elapsed
        self.assertEqual(len(self.client.calls_named("get_presence")), 2)

        self.client.presence = menus_presence()
        bot._tick(1005.9)
        self.assertEqual(len(self.client.calls_named("get_presence")), 2)

        bot._tick(1006.0)  # next offline slot
        self.assertEqual(len(self.client.calls_named("get_presence")), 3)
        self.assertEqual(bot._effective_state, "MENUS")

        bot._tick(1006.9)
        self.assertEqual(len(self.client.calls_named("get_presence")), 3)
        bot._tick(1007.0)  # online interval is STATE_POLL_INTERVAL (1.0)
        self.assertEqual(len(self.client.calls_named("get_presence")), 4)

    def test_prepare_run_resets_state_between_runs(self):
        bot = self.prepare()
        bot._effective_state = "INGAME"
        bot._pending_requeue = True
        bot._held_keys = ["w"]
        bot._had_match = True

        bot._prepare_run()
        self.assertEqual(bot._effective_state, "STARTING")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._held_keys, [])
        self.assertFalse(bot._had_match)
        self.assertEqual(bot._action_count, 0)


class LoggingAndEmissionTests(BotHarness):
    def test_log_helpers_create_file_and_format(self):
        self.bot._log_status("hello world")
        self.bot._action_log("LOCK AGENT", "Raze")

        lines = self.log_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(
            lines[0], r"^\[\d{2}:\d{2}:\d{2}(AM|PM)\] hello world$"
        )
        self.assertRegex(
            lines[1],
            r"^\[\d{2}:\d{2}:\d{2}(AM|PM)\] action: LOCK AGENT -> Raze$",
        )

    def test_module_log_helpers(self):
        log_dir = str(self.log_dir)
        valoguard.check_files(log_dir)
        valoguard.status_logger("status line", log_dir)
        valoguard.logger("12:00:00PM", "FORWARD", "0", log_dir)
        text = self.log_text()
        self.assertIn("status line", text)
        self.assertIn("[12:00:00PM] action: FORWARD -> 0", text)
        self.assertRegex(valoguard.current_time_str(), r"^\d{2}:\d{2}:\d{2}(AM|PM)$")

    def test_log_write_failure_prints_to_stderr_instead_of_raising(self):
        blocker = self.tmp_path / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        bot = self.make_bot(log_dir=str(blocker))

        from contextlib import redirect_stderr
        from io import StringIO

        captured = StringIO()
        with redirect_stderr(captured):
            bot._log_status("hello")
        self.assertIn("ValoGuard log write failed", captured.getvalue())

    def test_default_log_dir_uses_localappdata_and_falls_back(self):
        import os
        from unittest import mock

        with mock.patch.dict(
            os.environ, {"LOCALAPPDATA": r"C:\Users\Test\AppData\Local"}
        ):
            self.assertEqual(
                valoguard.default_log_dir(),
                r"C:\Users\Test\AppData\Local\ValoGuard\logs",
            )
        with mock.patch.dict(
            os.environ,
            {"LOCALAPPDATA": "", "APPDATA": r"C:\Users\Test\AppData\Roaming"},
            clear=False,
        ):
            self.assertEqual(
                valoguard.default_log_dir(),
                r"C:\Users\Test\AppData\Roaming\ValoGuard\logs",
            )
        with mock.patch.dict(
            os.environ, {"LOCALAPPDATA": "", "APPDATA": ""}, clear=False
        ):
            self.assertEqual(
                valoguard.default_log_dir(),
                os.path.join(
                    os.path.expanduser("~"), ".config", "valoguard", "logs"
                ),
            )

    def test_default_game_log_path(self):
        import os
        from unittest import mock

        with mock.patch.dict(
            os.environ, {"LOCALAPPDATA": r"C:\Users\Test\AppData\Local"}
        ):
            self.assertEqual(
                valoguard.default_game_log_path(),
                os.path.join(
                    r"C:\Users\Test\AppData\Local",
                    "VALORANT",
                    "Saved",
                    "Logs",
                    "ShooterGame.log",
                ),
            )
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}, clear=False):
            self.assertIsNone(valoguard.default_game_log_path())
        self.assertIsNotNone(valoguard.default_log_dir())

    def test_bot_uses_injected_paths_and_defaults(self):
        bot = ValoGuardBot(
            settings=self.store,
            keyboard_module=self.keyboard,
            window=self.window,
            log_dir=str(self.log_dir),
            game_log_path=None,
        )
        self.assertIsNone(bot._game_log_path)
        self.assertIsInstance(bot._focus_helper, valoguard.GameWindowFocus)
        self.assertIsInstance(bot._mouse, valoguard.MouseController)
        bot._prepare_run()
        self.assertIsNone(bot._game_log_identity)
        self.assertEqual(bot._game_log_offset, 0)
        self.assertEqual(bot._read_game_log_lines(), [])

    def test_emit_activity_dedupes_and_escapes(self):
        self.bot._emit_activity("in-game", 'say "hi"')
        self.assertEqual(
            self.window.scripts, ['on_bot_activity("IN-GAME", "SAY \\"HI\\"")']
        )

        self.bot._emit_activity("IN-GAME", 'say "hi"')
        self.assertEqual(len(self.window.scripts), 1)

        self.bot._emit_activity("LOBBY", "WAITING FOR MATCH")
        self.assertEqual(len(self.window.scripts), 2)
        self.assertEqual(self.bot._last_activity, ("LOBBY", "WAITING FOR MATCH"))

    def test_emit_js_swallows_window_errors_and_missing_window(self):
        self.window.error = RuntimeError("window destroyed")
        self.bot._emit_activity("LOBBY", "WAITING FOR MATCH")
        self.assertEqual(self.bot._last_activity, ("LOBBY", "WAITING FOR MATCH"))
        self.bot._emit_js("on_action()")

        bot = self.make_bot(window=None)
        bot._emit_activity("LOBBY", "WAITING FOR MATCH")
        bot._emit_js("on_action()")
        self.assertEqual(bot._last_activity, ("LOBBY", "WAITING FOR MATCH"))

    def test_legacy_helpers(self):
        actions = valoguard.MOVE_ACTIONS
        self.assertEqual(
            [action.keys for action in actions[:8]],
            [
                ("w",),
                ("w", "a"),
                ("w", "d"),
                ("s",),
                ("s", "a"),
                ("s", "d"),
                ("a",),
                ("d",),
            ],
        )
        self.assertEqual(len({action.name for action in actions}), len(actions))
        self.assertTrue(all(action.keys for action in actions))
        self.assertTrue(any(action.tap == "space" for action in actions))
        self.assertTrue(any(action.shots > 0 for action in actions))
        self.assertEqual(
            {action.direction for action in actions},
            {"forward", "backwards", "left", "right"},
        )
        self.assertEqual(valoguard.move(99), "ERROR: Index out of range")
        calls = []
        original = valoguard.perform_movement
        self.addCleanup(setattr, valoguard, "perform_movement", original)
        valoguard.perform_movement = calls.append
        self.assertEqual(valoguard.move(1), "FORWARD + LEFT")
        self.assertEqual(calls, [("w", "a")])

    def test_module_wrappers_use_default_bot(self):
        original = valoguard._default_bot
        self.addCleanup(setattr, valoguard, "_default_bot", original)
        valoguard._default_bot = None
        fake_window = FakeWindow()
        valoguard.set_window(fake_window)
        bot = valoguard._default_bot
        self.assertIsInstance(bot, ValoGuardBot)
        self.assertIs(bot._window, fake_window)
        # Stopping an idle default bot is a no-op, not an error.
        valoguard.stop()
        self.assertFalse(bot.running)


class OfflineTests(BotHarness):
    def test_riot_client_unavailable_logs_once_and_recovers(self):
        self.prepare()
        self.client.presence_error = RiotUnavailable(
            "Riot Client lockfile not found. Start Riot Client and try again."
        )
        self.poll()

        self.assertEqual(self.bot._effective_state, "OFFLINE")
        self.assertEqual(
            self.window.last_activity(), ("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")
        )
        needle = "Riot Client unavailable: Riot Client lockfile not found."
        self.assertEqual(len(self.log_lines_matching(needle)), 1)

        self.poll()
        self.assertEqual(self.bot._effective_state, "OFFLINE")
        self.assertEqual(len(self.log_lines_matching(needle)), 1)
        self.assertEqual(
            self.activity_count(
                self.window, ("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")
            ),
            1,
        )

        self.client.presence_error = None
        self.client.presence = menus_presence()
        self.poll()
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.assertEqual(
            self.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )

        # After a successful poll the offline message is logged again.
        self.client.presence_error = RiotUnavailable(
            "Riot Client lockfile not found. Start Riot Client and try again."
        )
        self.poll()
        self.assertEqual(self.bot._effective_state, "OFFLINE")
        self.assertEqual(len(self.log_lines_matching(needle)), 2)

    def test_unexpected_presence_exception_enters_offline(self):
        self.prepare()
        self.client.presence_error = RuntimeError("weird failure")
        self.poll()
        self.assertEqual(self.bot._effective_state, "OFFLINE")
        self.assertEqual(
            self.window.last_activity(), ("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Riot Client unavailable: Unexpected error: RuntimeError('weird failure')"
                )
            ),
            1,
        )

    def test_valorant_offline_never_requeues(self):
        res = self.spawn(auto_requeue=True)
        res.client.presence = presence("OFFLINE")
        res.bot._poll_state(self.clock.now)

        self.assertEqual(res.bot._effective_state, "OFFLINE")
        self.assertEqual(
            res.window.last_activity(), ("WAITING FOR VALORANT", "LAUNCH THE GAME")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "VALORANT not running - waiting for game", res.log_dir
                )
            ),
            1,
        )
        self.assertEqual(res.client.calls_named("join_queue"), [])

        res.bot._poll_state(self.clock.now)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "VALORANT not running - waiting for game", res.log_dir
                )
            ),
            1,
        )

        # Activating while VALORANT is closed still starts the queue once the
        # game reaches the lobby (auto-requeue was already on).
        res.client.presence = menus_presence()
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )
        self.assertFalse(res.bot._pending_requeue)
        self.assertFalse(res.bot._match_end_processed)
        self.assertEqual(
            res.client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            self.log_lines_matching("Match ended", res.log_dir), []
        )

    def test_disconnect_cancels_pending_requeue(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")

        client.core_match_id = None
        client.join_error = RiotRequestError(
            "lobby busy", status=400, code="BAD_REQUEST", transient=False
        )
        bot._poll_state(self.clock.now)  # 404 #1 -> CHECKING
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME, requeue fails once
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("join_queue")), 1)

        client.presence_error = RiotUnavailable("Riot Client closed")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "OFFLINE")
        self.assertFalse(bot._pending_requeue)
        self.assertFalse(bot._had_match)
        self.assertFalse(bot._match_end_processed)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Connection lost - auto-requeue canceled", res.log_dir
                )
            ),
            1,
        )
        self.assertEqual(
            res.window.last_activity(), ("WAITING FOR RIOT CLIENT", "OPEN RIOT CLIENT")
        )

        client.presence_error = None
        client.join_error = None
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertFalse(bot._pending_requeue)


class AutoRequeueTests(BotHarness):
    def enter_ingame(self, queue_id="swiftplay", match_id=MATCH_ID):
        self.client.presence = ingame_presence(queue_id=queue_id)
        self.client.core_match_id = match_id
        self.poll()
        self.assertEqual(self.bot._effective_state, "INGAME")

    def test_activation_with_requeue_starts_queue_in_idle_lobby(self):
        res = self.spawn(auto_requeue=True)
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertFalse(res.bot._pending_requeue)
        self.assertEqual(
            res.client.calls_named("get_party"), [("get_party",)]
        )
        self.assertEqual(
            res.client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(res.client.calls_named("set_party_queue"), [])
        self.assertEqual(self.log_lines_matching("Match ended", res.log_dir), [])
        self.assertIn(
            "Auto-requeue enabled on activation - starting queue",
            self.log_text(res.log_dir),
        )
        self.assertRegex(
            self.log_text(res.log_dir), r"action: AUTO-REQUEUE -> swiftplay"
        )

        # Following polls honor the queueing grace period and do not rejoin.
        self.clock.advance(1.0)
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "QUEUEING")
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertEqual(len(res.client.calls_named("join_queue")), 1)

        # Once the grace period expires without queue presence, the bot does
        # not keep joining forever; it only joins again after a match.
        self.clock.advance(valoguard.AUTO_QUEUEING_GRACE_SECONDS)
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )
        self.assertEqual(len(res.client.calls_named("join_queue")), 1)
        self.assertEqual(len(res.client.calls_named("get_mmr")), 0)

    def test_idle_lobby_never_queues_with_requeue_off(self):
        res = self.spawn(auto_requeue=False)
        for _ in range(5):
            self.clock.advance(1.0)
            res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )
        self.assertFalse(res.bot._pending_requeue)
        self.assertEqual(res.client.calls_named("get_party"), [])
        self.assertEqual(res.client.calls_named("join_queue"), [])
        self.assertEqual(res.client.calls_named("set_party_queue"), [])

    def test_enabling_requeue_after_activation_does_not_start_queue(self):
        res = self.spawn(auto_requeue=False)
        res.client.presence = menus_presence()
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.assertEqual(res.client.calls_named("join_queue"), [])

        res.store.update({"auto_requeue": True})
        self.clock.advance(1.0)
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )
        self.assertEqual(res.client.calls_named("join_queue"), [])

    def test_activation_queue_skips_when_already_queueing(self):
        res = self.spawn(auto_requeue=True)
        res.client.presence = menus_presence(party_state="MATCHMAKING")
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "QUEUEING")
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertEqual(res.client.calls_named("get_party"), [])
        self.assertEqual(res.client.calls_named("join_queue"), [])
        self.assertFalse(res.bot._activation_auto_queue)

    def test_match_end_coregame_404_arms_requeue_and_joins(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertTrue(bot._had_match)
        self.assertEqual(
            res.window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE")
        )

        # First 404 is not enough to declare the match over.
        client.core_match_id = None
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertFalse(bot._pending_requeue)
        self.assertFalse(bot._core_live_ok)
        self.assertEqual(
            res.window.last_activity(), ("IN-GAME", "CHECKING MATCH STATE")
        )
        self.assertEqual(client.calls_named("get_party"), [])

        # Second 404 confirms the match ended and queues are joined.
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertTrue(bot._match_end_processed)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(client.calls_named("get_party"), [("get_party",)])
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(client.calls_named("set_party_queue"), [])
        self.assertEqual(len(client.calls_named("get_coregame_match_id")), 3)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

        log = self.log_text(res.log_dir)
        self.assertIn("Match started - anti-AFK active", log)
        self.assertIn("Match ended - auto-requeue enabled (swiftplay)", log)
        self.assertRegex(log, r"action: AUTO-REQUEUE -> swiftplay")

    def test_match_end_disabled_stays_in_lobby(self):
        self.prepare()
        self.enter_ingame()
        self.client.core_match_id = None
        self.poll()
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.poll()
        self.assertEqual(self.bot._effective_state, "POSTGAME")
        self.assertFalse(self.bot._pending_requeue)
        self.assertTrue(self.bot._match_end_processed)
        self.assertEqual(
            self.window.last_activity(), ("POST-GAME", "AUTO-REQUEUE OFF")
        )
        self.assertEqual(self.client.calls_named("get_party"), [])
        self.assertEqual(self.client.calls_named("join_queue"), [])
        self.assertIn(
            "Match ended - auto-requeue disabled; staying in lobby",
            self.log_text(),
        )

        self.client.presence = menus_presence()
        self.poll()
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.assertEqual(
            self.window.last_activity(), ("LOBBY", "AUTO-REQUEUE OFF")
        )
        self.assertEqual(self.client.calls_named("join_queue"), [])

    def test_presence_leaving_ingame_also_triggers_requeue(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")

        # Presence flips straight to MENUS; core-game is not polled again.
        client.presence = menus_presence(queue_id="swiftplay", party_state="DEFAULT")
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_coregame_match_id")), 1)
        self.assertTrue(bot._match_end_processed)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )
        self.assertIn(
            "Match ended - auto-requeue enabled (swiftplay)",
            self.log_text(res.log_dir),
        )

    def test_presence_leaving_ingame_with_requeue_off_does_not_join(self):
        self.prepare()
        self.enter_ingame()
        self.client.presence = menus_presence()
        self.poll()
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.assertTrue(self.bot._match_end_processed)
        self.assertFalse(self.bot._pending_requeue)
        self.assertEqual(self.client.calls_named("join_queue"), [])
        self.assertEqual(
            self.window.last_activity(), ("LOBBY", "AUTO-REQUEUE OFF")
        )

    def test_agent_select_dodge_never_requeues(self):
        res = self.spawn(auto_requeue=False, auto_lock_agent=False)
        client, bot = res.client, res.bot
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        res.store.update({"auto_requeue": True})

        client.presence = pregame_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "AUTO-LOCK OFF")
        )

        # Dodge / agent select ends without a match starting.
        client.presence = menus_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertFalse(bot._pending_requeue)
        self.assertFalse(bot._had_match)
        self.assertFalse(bot._match_end_processed)
        self.assertEqual(client.calls_named("get_party"), [])
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertIn(
            "Agent select ended before the match started - not requeueing",
            self.log_text(res.log_dir),
        )
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )

        bot._poll_state(self.clock.now)
        self.assertEqual(client.calls_named("join_queue"), [])

    def test_enabling_auto_requeue_mid_postgame_does_not_arm(self):
        self.prepare()
        self.enter_ingame()
        self.client.core_match_id = None
        self.poll()  # 404 #1
        self.poll()  # 404 #2 -> POSTGAME, disabled
        self.assertEqual(self.bot._effective_state, "POSTGAME")
        self.assertFalse(self.bot._pending_requeue)
        self.assertEqual(self.client.calls_named("get_party"), [])

        self.store.update({"auto_requeue": True})
        self.poll()  # still postgame (presence INGAME, core 404)
        self.assertEqual(self.bot._effective_state, "POSTGAME")
        self.assertFalse(self.bot._pending_requeue)
        self.assertTrue(self.bot._match_end_processed)
        self.assertEqual(self.client.calls_named("get_party"), [])
        self.assertEqual(
            self.window.last_activity(), ("POST-GAME", "WAITING FOR MATCH")
        )

        self.client.presence = menus_presence()
        self.poll()
        self.assertEqual(self.bot._effective_state, "MENUS")
        self.assertFalse(self.bot._pending_requeue)
        self.assertEqual(self.client.calls_named("join_queue"), [])
        self.assertEqual(
            self.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )

        # A new match end does arm the requeue.
        self.client.presence = ingame_presence()
        self.client.core_match_id = MATCH_ID
        self.poll()
        self.assertEqual(self.bot._effective_state, "INGAME")
        self.client.core_match_id = None
        self.poll()  # 404 #1
        self.poll()  # 404 #2 -> POSTGAME, enabled
        self.assertEqual(
            self.client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            len(self.log_lines_matching("Match ended - auto-requeue disabled")), 1
        )
        self.assertEqual(
            len(self.log_lines_matching("Match ended - auto-requeue enabled")), 1
        )

    def test_disabling_auto_requeue_mid_postgame_cancels_pending(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.clock.advance(1.0)
        client.core_match_id = None
        client.join_error = RiotRequestError(
            "lobby busy", status=400, code="BAD_REQUEST", transient=False
        )
        bot._poll_state(self.clock.now)  # 404 #1
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME + failed attempt

        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "RETRYING REQUEUE")
        )

        res.store.update({"auto_requeue": False})
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-requeue disabled - staying in lobby", res.log_dir
                )
            ),
            1,
        )
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "AUTO-REQUEUE OFF")
        )

        self.clock.advance(10.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        client.presence = menus_presence()
        client.join_error = None
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "AUTO-REQUEUE OFF")
        )

    def test_disabling_auto_requeue_before_match_end_prevents_requeue(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        res.store.update({"auto_requeue": False})
        client.core_match_id = None
        bot._poll_state(self.clock.now)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertIn(
            "Match ended - auto-requeue disabled; staying in lobby",
            self.log_text(res.log_dir),
        )

    def test_requeue_sets_queue_when_party_queue_differs(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party = make_party(queue_id="unrated")
        client.presence = menus_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)
        self.assertEqual(
            [c for c in client.calls if c[0] in ("set_party_queue", "join_queue")],
            [
                ("set_party_queue", PARTY_ID, "swiftplay"),
                ("join_queue", PARTY_ID),
            ],
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_uses_queue_from_party_when_presence_has_none(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id=None)
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(queue_id="swiftplay")
        client.presence = menus_presence(queue_id=None)
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(client.calls_named("set_party_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_not_eligible(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(eligible=("unrated",))
        client.presence = menus_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._effective_state, "MENUS")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "QUEUE NOT AVAILABLE")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(client.calls_named("set_party_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "QUEUE NOT AVAILABLE")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Queue 'swiftplay' is not available "
            "for this party (eligible: unrated).",
            self.log_text(res.log_dir),
        )

    def test_requeue_not_party_leader_skipped(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(is_owner=False)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "SKIPPED - NOT PARTY LEADER")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "SKIPPED - NOT PARTY LEADER")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Only the party leader can requeue. "
            "Queue manually or become party leader.",
            self.log_text(res.log_dir),
        )

    def test_requeue_party_not_ready_skipped(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(member_count=2, ready=False)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "SKIPPED - PARTY NOT READY")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "SKIPPED - PARTY NOT READY")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Not all party members are ready in the lobby.",
            self.log_text(res.log_dir),
        )

    def test_requeue_solo_unready_member_still_joins(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(member_count=1, ready=False)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_no_party_404(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party_error = RiotRequestError(
            "resource not found",
            status=404,
            code="RESOURCE_NOT_FOUND",
            transient=False,
        )
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "NO PARTY FOUND")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "NO PARTY FOUND")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: No active party was found for this account.",
            self.log_text(res.log_dir),
        )

    def test_requeue_party_none_reports_no_party(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = None
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "NO PARTY FOUND")
        self.assertEqual(client.calls_named("join_queue"), [])

    def test_requeue_unexpected_party_state_fails(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(state="CUSTOM_GAME_SETUP")
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "REQUEUE FAILED - SEE LOG")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "REQUEUE FAILED - SEE LOG")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Party is not in a queueable state "
            "(CUSTOM_GAME_SETUP).",
            self.log_text(res.log_dir),
        )

    def test_requeue_leaving_matchmaking_retries_then_succeeds(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party = make_party(state="LEAVING_MATCHMAKING")
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)  # T0 attempt 1 -> transient RequeueError
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "RETRYING REQUEUE")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-requeue attempt failed, retrying: Party is still leaving matchmaking.",
                    res.log_dir,
                )
            ),
            1,
        )

        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # T0+1: too early
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "RETRYING REQUEUE")
        )

        client.party = make_party(state="DEFAULT")
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # T0+2: retry succeeds
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("get_party")), 2)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_transient_error_backoff_and_give_up(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party_error = RiotRequestError(
            "try later", status=503, code="UNAVAILABLE", transient=True
        )
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)  # attempt 1, next in 2s
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertTrue(bot._pending_requeue)

        self.clock.advance(1.875)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 1)

        self.clock.advance(0.125)  # +2.0
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 2)
        self.assertEqual(bot._requeue_attempts, 2)

        self.clock.advance(4.875)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 2)

        self.clock.advance(0.125)  # +5.0 -> +7.0 total
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 3)
        self.assertEqual(bot._requeue_attempts, 3)

        self.clock.advance(9.875)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 3)

        self.clock.advance(0.125)  # +10.0 -> +17.0 total
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 4)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(bot._requeue_notice, "REQUEUE FAILED - SEE LOG")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "REQUEUE FAILED - SEE LOG")
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(
            log.count("Auto-requeue attempt failed, retrying: try later"), 1
        )
        self.assertEqual(
            log.count("Auto-requeue failed after 4 attempts: try later"), 1
        )
        self.assertNotIn("Auto-requeue skipped/failed", log)

        self.clock.advance(100.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 4)

    def test_requeue_nontransient_error_on_menus_is_permanent(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party_error = RiotRequestError(
            "nope", status=400, code="BAD_REQUEST", transient=False
        )
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)

        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "REQUEUE FAILED - SEE LOG")
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "REQUEUE FAILED - SEE LOG")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-requeue skipped/failed: nope", res.log_dir
                )
            ),
            1,
        )

        self.clock.advance(100.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 1)

    def test_requeue_riot_unavailable_is_retried(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party_error = RiotUnavailable("Riot Client closed")
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "RETRYING REQUEUE")
        )

        client.party_error = None
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pending_requeue)
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("get_party")), 2)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_on_postgame_retries_every_6s_until_lobby_is_reachable(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)  # T=1000 INGAME

        client.core_match_id = None
        client.join_error = RiotRequestError(
            "cannot join from postgame",
            status=400,
            code="BAD_REQUEST",
            transient=False,
        )
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # 404 #1
        self.assertEqual(bot._effective_state, "INGAME")
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME + attempt 1
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "RETRYING REQUEUE")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-requeue attempt on post-game screen failed: cannot join from postgame",
                    res.log_dir,
                )
            ),
            1,
        )

        self.clock.advance(5.875)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("join_queue")), 1)

        self.clock.advance(0.125)  # +6.0 -> attempt 2
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("join_queue")), 2)
        self.assertEqual(bot._requeue_attempts, 2)

        # The post-game screen can stay up for several minutes (for example a
        # player who leaves the post-game screen open). The requeue stays
        # armed and keeps retrying every 6 seconds instead of giving up.
        for _ in range(40):
            self.clock.advance(6.0)
            bot._poll_state(self.clock.now)

        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 42)
        self.assertEqual(len(client.calls_named("join_queue")), 42)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "RETRYING REQUEUE")
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(
            log.count("Auto-requeue attempt on post-game screen failed: cannot join from postgame"),
            1,
        )
        self.assertNotIn("Auto-requeue failed while on post-game screen", log)
        self.assertNotIn("Auto-requeue attempt failed, retrying", log)

        # As soon as the party API accepts the join, the pending requeue goes
        # through without waiting for the lobby screen to refresh.
        client.join_error = None
        self.clock.advance(6.0)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(len(client.calls_named("join_queue")), 43)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_permanent_error_on_postgame_stops_immediately(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party = make_party(is_owner=False)
        client.core_match_id = None
        bot._poll_state(self.clock.now)  # 404 #1
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME + permanent error
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_notice, "SKIPPED - NOT PARTY LEADER")
        self.assertEqual(len(client.calls_named("join_queue")), 0)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "SKIPPED - NOT PARTY LEADER")
        )
        self.assertIn(
            "Auto-requeue skipped/failed: Only the party leader can requeue.",
            self.log_text(res.log_dir),
        )

        self.clock.advance(60.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_party")), 1)

    def test_requeue_403_after_returning_to_menus_is_retried(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.presence = menus_presence()
        client.join_error = RiotRequestError(
            "forbidden",
            status=403,
            code="FORBIDDEN",
            transient=False,
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "RETRYING REQUEUE")
        )

        client.join_error = None
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # too early (2s backoff)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(len(client.calls_named("join_queue")), 2)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_requeue_postgame_retry_resets_when_returning_to_menus(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.join_script = [
            RiotRequestError(
                "postgame busy", status=400, code="BAD_REQUEST", transient=False
            )
        ]
        client.core_match_id = None
        bot._poll_state(self.clock.now)  # 404 #1
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME + attempt 1 fails
        self.assertEqual(bot._requeue_attempts, 1)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("join_queue")), 1)

        # Presence reaches the lobby one second later, long before the 6s
        # post-game retry: the retry counter resets and the join happens now.
        self.clock.advance(1.0)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._requeue_attempts, 0)
        self.assertEqual(len(client.calls_named("join_queue")), 2)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )
        log = self.log_text(res.log_dir)
        self.assertIn(
            "Auto-requeue attempt on post-game screen failed: postgame busy", log
        )
        self.assertNotIn("Auto-requeue attempt failed, retrying", log)

    def test_requeue_already_in_queue_returns_queue_without_joining(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)

        client.party = make_party(state="MATCHMAKING", queue_id="swiftplay")
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("get_party")), 1)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(client.calls_named("set_party_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )
        self.assertRegex(
            self.log_text(res.log_dir), r"action: AUTO-REQUEUE -> swiftplay"
        )

    def test_requeue_success_shows_queueing_during_grace_and_presence(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)  # 1000 INGAME

        client.presence = menus_presence(queue_id="swiftplay", party_state="DEFAULT")
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)  # 1001 join succeeds -> grace until 1016
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._auto_queueing_until, self.clock.now + 15.0)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

        # Presence has not caught up yet, but the grace period keeps QUEUEING.
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

        # Party presence confirms matchmaking.
        client.presence = menus_presence(
            queue_id="swiftplay", party_state="MATCHMAKING"
        )
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

        # If presence never confirms, the grace expires and the bot falls back
        # to the lobby state.
        client.presence = menus_presence(queue_id="swiftplay", party_state="DEFAULT")
        self.clock.advance(13.0)  # now = 1001 + 15 = 1016
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "WAITING FOR MATCH")
        )

    def test_manual_queue_clears_previous_requeue_notice(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.party = make_party(is_owner=False)
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._requeue_notice, "SKIPPED - NOT PARTY LEADER")

        client.presence = menus_presence(
            queue_id="swiftplay", party_state="MATCHMAKING"
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertIsNone(bot._requeue_notice)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )


class RankStopTests(BotHarness):
    def start_match_and_end(self, res, advance=1.0):
        client, bot = res.client, res.bot
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")
        self.clock.advance(advance)
        client.core_match_id = None
        bot._poll_state(self.clock.now)  # 404 #1
        self.clock.advance(advance)
        bot._poll_state(self.clock.now)  # 404 #2 -> POSTGAME + requeue
        self.assertEqual(bot._effective_state, "POSTGAME")

    def test_stops_when_rank_at_or_below_target(self):
        cases = (
            (3, 3, "Iron 1"),
            (3, 15, "Iron 1"),
            (12, 15, "Gold 1"),
            (15, 15, "Platinum 1"),
            (21, 27, "Ascendant 1"),
            (27, 27, "Radiant"),
        )
        for tier, target, rank_name in cases:
            with self.subTest(tier=tier, target=target):
                res = self.spawn(
                    auto_requeue=True,
                    stop_at_rank=True,
                    stop_at_rank_tier=target,
                )
                res.client.mmr = make_mmr(tier=tier, ranked_rating=42)
                self.start_match_and_end(res)
                bot, client = res.bot, res.client
                target_name = valoguard.competitive_tier_name(target)
                self.assertFalse(bot._pending_requeue)
                self.assertTrue(bot._stopped_at_rank)
                self.assertEqual(
                    client.calls_named("get_mmr"), [("get_mmr", None)]
                )
                self.assertEqual(client.calls_named("get_party"), [])
                self.assertEqual(client.calls_named("join_queue"), [])
                self.assertEqual(
                    res.window.last_activity(),
                    ("POST-GAME", f"STOPPED AT {rank_name.upper()}"),
                )
                log = self.log_text(res.log_dir)
                self.assertIn(
                    f"Match ended - auto-requeue enabled (swiftplay); "
                    f"stop at {target_name} or below",
                    log,
                )
                self.assertIn(
                    f"Competitive rank: {rank_name} (42 RR) "
                    f"(stop target: {target_name} or below)",
                    log,
                )
                self.assertIn(
                    f"Auto-requeue stopped: rank {rank_name} is at or below "
                    f"target {target_name}",
                    log,
                )
                self.assertIn(
                    f"action: STOP AT RANK -> {rank_name} <= {target_name}",
                    log,
                )

                # Returning to the lobby keeps the notice and never queues.
                self.clock.advance(1.0)
                client.presence = menus_presence()
                bot._poll_state(self.clock.now)
                self.assertEqual(bot._effective_state, "MENUS")
                self.assertTrue(bot._stopped_at_rank)
                self.assertEqual(
                    res.window.last_activity(),
                    ("LOBBY", f"STOPPED AT {rank_name.upper()}"),
                )
                self.clock.advance(10.0)
                bot._poll_state(self.clock.now)
                self.assertEqual(len(client.calls_named("get_mmr")), 1)
                self.assertEqual(client.calls_named("join_queue"), [])
                self.assertEqual(client.calls_named("get_party"), [])

    def test_above_target_requeues_after_rank_check(self):
        cases = (
            (4, 3, "Iron 2"),
            (13, 12, "Gold 2"),
            (16, 15, "Platinum 2"),
            (27, 26, "Radiant"),
        )
        for tier, target, rank_name in cases:
            with self.subTest(tier=tier, target=target):
                res = self.spawn(
                    auto_requeue=True,
                    stop_at_rank=True,
                    stop_at_rank_tier=target,
                )
                res.client.mmr = make_mmr(tier=tier, ranked_rating=77)
                self.start_match_and_end(res)
                bot, client = res.bot, res.client
                target_name = valoguard.competitive_tier_name(target)
                self.assertEqual(
                    client.call_names()[-3:],
                    ["get_mmr", "get_party", "join_queue"],
                )
                self.assertEqual(
                    client.calls_named("get_mmr"), [("get_mmr", None)]
                )
                self.assertEqual(
                    client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
                )
                self.assertFalse(bot._pending_requeue)
                self.assertFalse(bot._stopped_at_rank)
                self.assertEqual(
                    res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
                )
                log = self.log_text(res.log_dir)
                self.assertIn(
                    f"Competitive rank: {rank_name} (77 RR) "
                    f"(stop target: {target_name} or below)",
                    log,
                )
                self.assertNotIn("Auto-requeue stopped", log)
                self.assertNotIn("action: STOP AT RANK", log)

    def test_unranked_allows_requeue_without_stopping(self):
        for tier in (0, 1, 2):
            with self.subTest(tier=tier):
                res = self.spawn(
                    auto_requeue=True,
                    stop_at_rank=True,
                    stop_at_rank_tier=15,
                )
                res.client.mmr = make_mmr(tier=tier, ranked_rating=0)
                self.start_match_and_end(res)
                client, bot = res.client, res.bot
                self.assertEqual(
                    client.calls_named("get_mmr"), [("get_mmr", None)]
                )
                self.assertEqual(
                    client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
                )
                self.assertFalse(bot._stopped_at_rank)
                self.assertEqual(
                    res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
                )
                self.assertIn(
                    "Competitive rank: Unranked "
                    "(stop target: Platinum 1 or below)",
                    self.log_text(res.log_dir),
                )

    def test_stop_disabled_skips_rank_lookup(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=False, stop_at_rank_tier=15
        )
        res.client.mmr = make_mmr(tier=3, ranked_rating=0)
        self.start_match_and_end(res)
        self.assertEqual(res.client.calls_named("get_mmr"), [])
        self.assertEqual(
            res.client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

    def test_requeue_disabled_does_not_stop_or_fetch_rank(self):
        res = self.spawn(
            auto_requeue=False, stop_at_rank=True, stop_at_rank_tier=15
        )
        res.client.mmr = make_mmr(tier=12, ranked_rating=0)
        self.start_match_and_end(res)
        self.assertEqual(res.client.calls_named("get_mmr"), [])
        self.assertEqual(res.client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "AUTO-REQUEUE OFF")
        )

    def test_stop_target_defaults_to_iron_1(self):
        res = self.spawn(auto_requeue=True, stop_at_rank=True)
        res.client.mmr = make_mmr(tier=3, ranked_rating=0)
        self.start_match_and_end(res)
        self.assertEqual(res.client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "STOPPED AT IRON 1")
        )

    def test_presence_leaving_match_checks_rank_before_requeue(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr = make_mmr(tier=12, ranked_rating=1)
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        client.presence = menus_presence(
            queue_id="swiftplay", party_state="DEFAULT"
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(client.calls_named("get_mmr"), [("get_mmr", None)])
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertTrue(bot._stopped_at_rank)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "STOPPED AT GOLD 1")
        )

    def test_rank_fetch_error_pauses_requeue_then_retries(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr_error = RiotRequestError(
            "mmr unavailable", status=503, code="UNAVAILABLE", transient=True
        )
        self.start_match_and_end(res)
        self.assertEqual(len(client.calls_named("get_mmr")), 1)
        self.assertEqual(client.calls_named("get_party"), [])
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertTrue(bot._pending_requeue)
        self.assertFalse(bot._stopped_at_rank)
        self.assertEqual(bot._rank_check_failures, 1)
        self.assertEqual(
            bot._next_requeue_at, self.clock.now + valoguard.RANK_RETRY_SECONDS
        )
        self.assertEqual(
            res.window.last_activity(),
            ("POST-GAME", "RANK CHECK FAILED - RETRYING"),
        )
        self.assertIn(
            "Rank check failed, requeue paused: mmr unavailable",
            self.log_text(res.log_dir),
        )

        # Too early: no second read.
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_mmr")), 1)

        # After the backoff a second failure is retried silently in the log.
        self.clock.advance(5.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_mmr")), 2)
        self.assertEqual(bot._rank_check_failures, 2)
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Rank check failed, requeue paused", res.log_dir
                )
            ),
            1,
        )
        self.assertEqual(client.calls_named("join_queue"), [])

        # API recovers and rank is above the target -> requeue succeeds.
        client.mmr_error = None
        client.mmr = make_mmr(tier=16, ranked_rating=10)
        self.clock.advance(6.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_mmr")), 3)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(bot._rank_check_failures, 0)
        self.assertIsNone(bot._rank_notice)
        self.assertEqual(
            res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY")
        )

    def test_persistent_rank_error_eventually_allows_requeue(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr_error = RiotRequestError(
            "bad RSO claims", status=400, code="BAD_CLAIMS"
        )
        self.start_match_and_end(res)
        self.assertEqual(len(client.calls_named("get_mmr")), 1)
        self.assertEqual(client.calls_named("join_queue"), [])

        self.clock.advance(valoguard.RANK_RETRY_SECONDS)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_mmr")), 2)
        self.assertEqual(client.calls_named("join_queue"), [])

        self.clock.advance(valoguard.RANK_RETRY_SECONDS)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_mmr")), 3)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertIn(
            "Rank check unavailable (3 attempts) - queueing without rank check",
            self.log_text(res.log_dir),
        )
        self.assertFalse(bot._pending_requeue)

    def test_rank_fetch_error_then_rank_at_target_stops(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr_script = [
            RiotUnavailable("riot offline"),
            make_mmr(tier=12, ranked_rating=5),
        ]
        self.start_match_and_end(res)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(
            res.window.last_activity(),
            ("POST-GAME", "RANK CHECK FAILED - RETRYING"),
        )
        self.clock.advance(valoguard.RANK_RETRY_SECONDS)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pending_requeue)
        self.assertTrue(bot._stopped_at_rank)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "STOPPED AT GOLD 1")
        )

    def test_unknown_rank_is_retried_not_treated_as_unranked(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr = make_mmr(known=False)
        self.start_match_and_end(res)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(),
            ("POST-GAME", "RANK CHECK FAILED - RETRYING"),
        )
        self.assertIn(
            "Competitive rank could not be determined for the current act.",
            self.log_text(res.log_dir),
        )
        client.mmr = make_mmr(tier=16, ranked_rating=0)
        self.clock.advance(valoguard.RANK_RETRY_SECONDS)
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

    def test_unexpected_rank_error_is_held(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        res.client.mmr_error = RuntimeError("boom")
        self.start_match_and_end(res)
        self.assertTrue(res.bot._pending_requeue)
        self.assertEqual(res.client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(),
            ("POST-GAME", "RANK CHECK FAILED - RETRYING"),
        )
        self.assertIn(
            "Unexpected error: RuntimeError('boom')",
            self.log_text(res.log_dir),
        )

    def test_rank_is_cached_while_retrying_join(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr = make_mmr(tier=16, ranked_rating=10)
        client.join_error = RiotRequestError(
            "try again", status=503, code="UNAVAILABLE", transient=True
        )
        self.start_match_and_end(res)
        self.assertEqual(len(client.calls_named("get_mmr")), 1)
        self.assertEqual(len(client.calls_named("join_queue")), 1)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "RETRYING REQUEUE")
        )
        client.join_error = None
        self.clock.advance(valoguard.POSTGAME_REQUEUE_RETRY_SECONDS)
        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_mmr")), 1)
        self.assertEqual(len(client.calls_named("join_queue")), 2)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

    def test_lowering_target_after_stop_resumes_requeue(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        res.client.mmr = make_mmr(tier=15, ranked_rating=42)
        self.start_match_and_end(res)
        client, bot = res.client, res.bot
        self.assertTrue(bot._stopped_at_rank)

        # Raising the target keeps the stop in place.
        res.store.update({"stop_at_rank_tier": 21})
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._stopped_at_rank)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "STOPPED AT PLATINUM 1")
        )

        # Lowering it below the current rank lifts the stop immediately using
        # the cached rank (no second MMR fetch).
        res.store.update({"stop_at_rank_tier": 12})
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._stopped_at_rank)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(client.calls_named("get_mmr"), [("get_mmr", None)])
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        log = self.log_text(res.log_dir)
        self.assertIn("Rank stop no longer applies - auto-requeue resumed", log)
        self.assertIn("action: AUTO-REQUEUE -> rank stop lifted", log)

    def test_disabling_stop_after_stop_resumes_requeue(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        res.client.mmr = make_mmr(tier=15, ranked_rating=42)
        self.start_match_and_end(res)
        client, bot = res.client, res.bot
        self.assertTrue(bot._stopped_at_rank)
        res.store.update({"stop_at_rank": False})
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._stopped_at_rank)
        self.assertEqual(client.calls_named("get_mmr"), [("get_mmr", None)])
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

    def test_disabling_stop_during_rank_failure_pause_resumes_immediately(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr_error = RiotRequestError(
            "mmr unavailable", status=503, code="UNAVAILABLE", transient=True
        )
        self.start_match_and_end(res)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(
            res.window.last_activity(),
            ("POST-GAME", "RANK CHECK FAILED - RETRYING"),
        )
        self.assertEqual(len(client.calls_named("get_mmr")), 1)

        # Turning the stop off lifts the pause without waiting for the backoff
        # and without another rank lookup.
        res.store.update({"stop_at_rank": False})
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertIsNone(bot._rank_notice)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(len(client.calls_named("get_mmr")), 1)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

    def test_disabling_auto_requeue_while_stopped_clears_notice(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        res.client.mmr = make_mmr(tier=12, ranked_rating=0)
        self.start_match_and_end(res)
        client, bot = res.client, res.bot
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "STOPPED AT GOLD 1")
        )
        res.store.update({"auto_requeue": False})
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._stopped_at_rank)
        self.assertIsNone(bot._requeue_notice)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "AUTO-REQUEUE OFF")
        )
        self.assertEqual(client.calls_named("join_queue"), [])

        # Re-enabling auto-requeue mid-post-game does not arm a requeue.
        res.store.update({"auto_requeue": True})
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "WAITING FOR MATCH")
        )

    def test_new_match_resets_rank_cache_and_rechecks(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr = make_mmr(tier=15, ranked_rating=42)
        self.start_match_and_end(res)
        self.assertTrue(bot._stopped_at_rank)
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "STOPPED AT PLATINUM 1")
        )

        # Player queues manually and starts another match.
        self.clock.advance(1.0)
        client.presence = pregame_presence(queue_id="swiftplay")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertFalse(bot._stopped_at_rank)
        self.assertIsNone(bot._requeue_notice)
        self.assertFalse(bot._rank_checked_for_match)

        self.clock.advance(1.0)
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertTrue(bot._had_match)

        # The next match ends with a lower rank; rank is fetched again.
        client.mmr = make_mmr(tier=12, ranked_rating=3)
        self.clock.advance(1.0)
        client.core_match_id = None
        bot._poll_state(self.clock.now)
        self.clock.advance(1.0)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertEqual(len(client.calls_named("get_mmr")), 2)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "STOPPED AT GOLD 1")
        )

    def test_manual_queue_clears_stop_notice(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        res.client.mmr = make_mmr(tier=15, ranked_rating=42)
        self.start_match_and_end(res)
        client, bot = res.client, res.bot
        self.clock.advance(1.0)
        client.presence = menus_presence(
            queue_id="swiftplay", party_state="MATCHMAKING"
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertFalse(bot._stopped_at_rank)
        self.assertIsNone(bot._requeue_notice)
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertEqual(client.calls_named("join_queue"), [])

    def test_activation_queue_respects_rank_stop(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr = make_mmr(tier=12, ranked_rating=3)
        bot._poll_state(self.clock.now)
        self.assertEqual(client.calls_named("get_mmr"), [("get_mmr", None)])
        self.assertEqual(client.calls_named("get_party"), [])
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertTrue(bot._stopped_at_rank)
        self.assertFalse(bot._pending_requeue)
        self.assertEqual(
            res.window.last_activity(), ("LOBBY", "STOPPED AT GOLD 1")
        )
        log = self.log_text(res.log_dir)
        self.assertIn(
            "Auto-requeue enabled on activation - starting queue", log
        )
        self.assertIn("Auto-requeue stopped: rank Gold 1 is at or below target Platinum 1", log)

    def test_activation_queue_rank_above_target_joins(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr = make_mmr(tier=16, ranked_rating=20)
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.call_names()[-4:],
            ["get_presence", "get_mmr", "get_party", "join_queue"],
        )
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertFalse(bot._stopped_at_rank)
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

    def test_activation_queue_rank_failure_retries_before_joining(self):
        res = self.spawn(
            auto_requeue=True, stop_at_rank=True, stop_at_rank_tier=15
        )
        client, bot = res.client, res.bot
        client.mmr_error = RiotUnavailable("riot offline")
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pending_requeue)
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(),
            ("LOBBY", "RANK CHECK FAILED - RETRYING"),
        )
        self.clock.advance(valoguard.RANK_RETRY_SECONDS)
        client.mmr_error = None
        client.mmr = make_mmr(tier=16, ranked_rating=0)
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(res.window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

    def test_enabling_stop_during_match_applies_at_match_end(self):
        res = self.spawn(auto_requeue=True)
        client, bot = res.client, res.bot
        client.mmr = make_mmr(tier=12, ranked_rating=0)
        client.presence = ingame_presence()
        client.core_match_id = MATCH_ID
        bot._poll_state(self.clock.now)
        res.store.update({"stop_at_rank": True, "stop_at_rank_tier": 15})
        client.core_match_id = None
        bot._poll_state(self.clock.now)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertEqual(client.calls_named("join_queue"), [])
        self.assertEqual(
            res.window.last_activity(), ("POST-GAME", "STOPPED AT GOLD 1")
        )
        self.assertIn(
            "Match ended - auto-requeue enabled (swiftplay); "
            "stop at Platinum 1 or below",
            self.log_text(res.log_dir),
        )


class AgentLockTests(BotHarness):
    def test_auto_lock_disabled_does_nothing(self):
        res = self.spawn(auto_lock_agent=False)
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "AUTO-LOCK OFF")
        )
        self.assertEqual(client.call_names(), ["get_presence"])
        self.assertIn(
            "Agent select detected (auto-lock off)", self.log_text(res.log_dir)
        )

    def test_auto_lock_selects_then_locks_random_owned_agent(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH]
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER])
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._effective_state, "PREGAME")
        # FixedRng identity shuffle => candidates preserve owned order minus
        # Chamber, so Raze is the first candidate.
        self.assertEqual(
            client.calls,
            [
                ("get_presence",),
                ("get_pregame_match",),
                ("get_owned_agents", False),
                ("select_agent", MATCH_ID, RAZE),
                ("lock_agent", MATCH_ID, RAZE),
            ],
        )
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(bot._pregame_locked_name, "Raze")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED RAZE")
        )
        log = self.log_text(res.log_dir)
        self.assertIn("Agent select detected (auto-lock: random)", log)
        self.assertRegex(log, r"action: LOCK AGENT -> Raze")

        # Further polls during the same pick phase do not re-lock.
        calls_before = len(client.calls)
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls[calls_before:], [("get_presence",)]
        )
        self.assertEqual(
            self.activity_count(res.window, ("AGENT SELECT", "LOCKED RAZE")), 1
        )


    def test_lock_random_agent_ignores_saved_target(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
        )
        res.store.update({"lock_random_agent": True})
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, CHAMBER)]
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )
        self.assertIn(
            "Agent select detected (auto-lock: random)",
            self.log_text(res.log_dir),
        )
        self.assertNotIn("Hush", self.log_text(res.log_dir))

    def test_lock_random_agent_off_uses_saved_target(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
            lock_random_agent=False,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, HUSH)]
        )
        self.assertIn(
            "Agent select detected (auto-lock: Hush)",
            self.log_text(res.log_dir),
        )

    def test_lock_random_agent_without_saved_target_still_locks_random(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE],
            lock_random_agent=False,
        )
        res.client.presence = pregame_presence()
        res.client.pregame = pregame_info()
        res.bot._poll_state(self.clock.now)
        self.assertEqual(
            res.client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, CHAMBER)],
        )

    def test_lock_random_agent_live_toggle_applies_next_poll(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
            lock_random_agent=False,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        res.store.update({"lock_random_agent": True})
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, CHAMBER)]
        )

    def test_auto_lock_prefers_selected_specific_agent(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("select_agent"), [("select_agent", MATCH_ID, HUSH)]
        )
        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, HUSH)]
        )
        self.assertEqual(bot._pregame_locked_name, "Hush")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED HUSH")
        )
        self.assertIn("Agent select detected (auto-lock: Hush)", self.log_text(res.log_dir))

    def test_auto_lock_falls_back_to_random_when_preferred_agent_taken(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[HUSH])
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, CHAMBER)]
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )
        self.assertIn(
            "Preferred agent Hush is already taken; falling back to random owned agent",
            self.log_text(res.log_dir),
        )

    def test_auto_lock_falls_back_to_random_when_preferred_agent_not_owned(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE],
            preferred_agent_id=HUSH,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, CHAMBER)]
        )
        self.assertIn(
            "Preferred agent Hush is not owned; falling back to random owned agent",
            self.log_text(res.log_dir),
        )

    def test_auto_lock_falls_back_on_409_when_preferred_agent_sniped(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            preferred_agent_id=HUSH,
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.lock_script = [
            RiotRequestError("already taken", status=409),
            None,
        ]
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, HUSH), ("lock_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(bot._pregame_locked_name, "Chamber")
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_auto_lock_excludes_taken_agents_from_candidates(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
            rng=FixedRng(shuffle=lambda items: items.reverse()),
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER, HUSH])
        bot._poll_state(self.clock.now)
        self.assertEqual(res.rng.shuffle_calls, 1)
        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, RAZE)]
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED RAZE")
        )

    def test_auto_lock_can_lock_agent_already_hovered_by_self(self):
        # parse_pregame excludes the local player from taken ids, so a hovered
        # agent remains a valid candidate.
        res = self.spawn(owned_agents=[AGENT_CHAMBER, AGENT_RAZE])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(
            agent_id=CHAMBER, self_state="selected", taken=[RAZE]
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("select_agent"),
            [("select_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_auto_lock_is_random_across_seeds(self):
        locked = set()
        for seed in range(40):
            store = SettingsStore(self.tmp_path / f"seed-{seed}.json")
            client = FakeClient(
                owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH]
            )
            client.presence = pregame_presence()
            client.pregame = pregame_info()
            clock = Clock()
            bot = ValoGuardBot(
                settings=store,
                client_factory=lambda c=client: c,
                keyboard_module=FakeKeyboard(),
                window=FakeWindow(),
                log_dir=str(self.tmp_path / f"seed-log-{seed}"),
                clock=clock,
                sleeper=lambda seconds: None,
                rng=random.Random(seed),
                focus_helper=None,
                game_log_path=None,
                mouse=None,
            )
            bot._prepare_run()
            bot._poll_state(clock.now)
            locks = client.calls_named("lock_agent")
            self.assertEqual(len(locks), 1)
            locked.add(locks[0][2])
        self.assertEqual(locked, {CHAMBER, RAZE, HUSH})

    def test_all_owned_agents_taken_waits_until_one_frees_up(self):
        res = self.spawn(owned_agents=[AGENT_CHAMBER, AGENT_RAZE])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER, RAZE])
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertTrue(bot._pregame_waiting_for_agent)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertEqual(client.calls_named("select_agent"), [])
        self.assertEqual(client.calls_named("lock_agent"), [])
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "WAITING - ALL OWNED TAKEN"),
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-lock waiting: all owned agents are selected or locked by teammates",
                    res.log_dir,
                )
            ),
            1,
        )

        # Keep watching well past PREGAME_MAX_LOCK_ATTEMPTS without failing.
        for _ in range(10):
            bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_waiting_for_agent)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertEqual(
            self.log_lines_matching("LOCK FAILED", res.log_dir), []
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-lock waiting: all owned agents", res.log_dir
                )
            ),
            1,
        )

        # A teammate releases Raze, so Chamber becomes available.
        client.pregame = pregame_info(taken=[RAZE])
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pregame_waiting_for_agent)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_agent_already_locked_is_detected_without_posting(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(agent_id=CHAMBER, self_state="locked")
        bot._poll_state(self.clock.now)

        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(client.calls_named("get_owned_agents"), [])
        self.assertEqual(client.calls_named("select_agent"), [])
        self.assertEqual(client.calls_named("lock_agent"), [])
        self.assertIn("Agent already locked: Chamber", self.log_text(res.log_dir))

        calls_before = len(client.calls)
        bot._poll_state(self.clock.now)
        self.assertEqual(client.calls[calls_before:], [("get_presence",)])

    def test_agent_already_locked_without_agent_id(self):
        res = self.spawn()
        res.client.presence = pregame_presence()
        res.client.pregame = pregame_info(agent_id=None, self_state="locked")
        res.bot._poll_state(self.clock.now)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED AGENT")
        )
        self.assertTrue(res.bot._pregame_done_match_id)

    def test_auto_lock_does_not_call_agent_name_when_not_locked(self):
        # Sanity guard: unlocking flow never touches agent_name.
        res = self.spawn(owned_agents=[AGENT_CHAMBER])
        res.client.presence = pregame_presence()
        res.client.pregame = pregame_info()
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.client.calls_named("agent_name"), [])

    def test_race_400_409_tries_next_candidate_in_same_poll(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH],
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.select_script = [None, None, None]
        client.lock_script = [
            RiotRequestError("taken", status=409, code="CONFLICT", transient=False),
            RiotRequestError("bad", status=400, code="BAD_REQUEST", transient=False),
            None,
        ]
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls[2:],
            [
                ("get_owned_agents", False),
                ("select_agent", MATCH_ID, CHAMBER),
                ("lock_agent", MATCH_ID, CHAMBER),
                ("select_agent", MATCH_ID, RAZE),
                ("lock_agent", MATCH_ID, RAZE),
                ("select_agent", MATCH_ID, HUSH),
                ("lock_agent", MATCH_ID, HUSH),
            ],
        )
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(bot._pregame_locked_name, "Hush")
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED HUSH")
        )
        log = self.log_text(res.log_dir)
        self.assertRegex(log, r"action: LOCK AGENT -> Hush")
        self.assertNotIn("LOCK FAILED", log)

    def test_race_only_tries_three_candidates_per_poll_then_retries(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH, AGENT_JETT],
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        conflict = RiotRequestError(
            "taken", status=409, code="CONFLICT", transient=False
        )
        client.lock_script = [conflict, conflict, conflict, None]
        bot._poll_state(self.clock.now)

        self.assertEqual(
            client.calls_named("select_agent"),
            [
                ("select_agent", MATCH_ID, CHAMBER),
                ("select_agent", MATCH_ID, RAZE),
                ("select_agent", MATCH_ID, HUSH),
            ],
        )
        self.assertEqual(len(client.calls_named("lock_agent")), 3)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertFalse(bot._pregame_failed)
        self.assertIsNone(bot._pregame_done_match_id)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKING... RETRY 1")
        )
        self.assertEqual(
            len(
                self.log_lines_matching(
                    "Auto-lock attempt failed, retrying: taken", res.log_dir
                )
            ),
            1,
        )

        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("select_agent")), 4)
        self.assertEqual(len(client.calls_named("lock_agent")), 4)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_lock_404_waits_for_pick_phase_without_counting_attempt(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.select_error = RiotRequestError(
            "not in pick phase",
            status=404,
            code="RESOURCE_NOT_FOUND",
            transient=False,
        )
        bot._poll_state(self.clock.now)

        self.assertEqual(bot._pregame_attempts, 0)
        self.assertFalse(bot._pregame_failed)
        self.assertIsNone(bot._pregame_done_match_id)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "WAITING FOR PICK PHASE"),
        )
        self.assertEqual(client.calls_named("lock_agent"), [])

        client.select_error = None
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_pregame_lookup_404_or_none_waits_for_pick_phase(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotRequestError(
            "resource not found",
            status=404,
            code="RESOURCE_NOT_FOUND",
            transient=False,
        )
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "WAITING FOR PICK PHASE"),
        )
        self.assertEqual(client.calls_named("get_owned_agents"), [])

        client.pregame_error = None
        client.pregame = None
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, 0)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "WAITING FOR PICK PHASE"),
        )

        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_permanent_pregame_error_fails_immediately(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotRequestError(
            "forbidden", status=403, code="FORBIDDEN", transient=False
        )
        bot._poll_state(self.clock.now)

        self.assertTrue(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(len(self.log_lines_matching("Auto-lock failed: forbidden", res.log_dir)), 1)
        self.assertNotIn("retrying", log)

        calls_before = len(client.calls)
        bot._poll_state(self.clock.now)
        self.assertEqual(client.calls[calls_before:], [("get_presence",)])

    def test_permanent_lock_error_fails_immediately(self):
        res = self.spawn(owned_agents=[AGENT_CHAMBER, AGENT_RAZE])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.lock_error = RiotRequestError(
            "not allowed", status=403, code="FORBIDDEN", transient=False
        )
        bot._poll_state(self.clock.now)

        self.assertTrue(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertEqual(
            client.calls_named("lock_agent"), [("lock_agent", MATCH_ID, CHAMBER)]
        )
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        self.assertEqual(
            len(self.log_lines_matching("Auto-lock failed: not allowed", res.log_dir)),
            1,
        )

    def test_transient_errors_retry_then_fail_after_max_attempts(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotRequestError(
            "down", status=503, code="UNAVAILABLE", transient=True
        )
        limit = valoguard.PREGAME_MAX_LOCK_ATTEMPTS
        self.assertGreaterEqual(limit, 15)
        for attempt in range(1, limit):
            bot._poll_state(self.clock.now)
            self.assertEqual(bot._pregame_attempts, attempt)
            self.assertFalse(bot._pregame_failed)
            self.assertEqual(
                res.window.last_activity(),
                ("AGENT SELECT", f"LOCKING... RETRY {attempt}"),
            )

        bot._poll_state(self.clock.now)  # last failure reaches the limit
        self.assertEqual(bot._pregame_attempts, limit)
        self.assertTrue(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(
            log.count("Auto-lock attempt failed, retrying: down"), 1
        )
        self.assertEqual(log.count("Auto-lock failed: down"), 1)
        self.assertEqual(len(client.calls_named("get_pregame_match")), limit)

        bot._poll_state(self.clock.now)
        self.assertEqual(len(client.calls_named("get_pregame_match")), limit)

    def test_transient_error_then_success(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotUnavailable("Riot Client restarting")
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKING... RETRY 1")
        )

        client.pregame_error = None
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_empty_owned_agents_retries_then_fails(self):
        res = self.spawn(owned_agents=[])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        limit = valoguard.PREGAME_MAX_LOCK_ATTEMPTS
        for attempt in range(1, limit):
            bot._poll_state(self.clock.now)
            self.assertEqual(bot._pregame_attempts, attempt)
            self.assertFalse(bot._pregame_failed)
            self.assertEqual(
                res.window.last_activity(),
                ("AGENT SELECT", f"LOCKING... RETRY {attempt}"),
            )
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, limit)
        self.assertTrue(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        self.assertEqual(client.calls_named("select_agent"), [])
        log = self.log_text(res.log_dir)
        self.assertEqual(
            log.count(
                "Auto-lock failed: no owned agents were returned by Riot"
            ),
            1,
        )

    def test_owned_agents_permanent_error_fails_immediately(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.owned_error = RiotRequestError(
            "bad request", status=400, code="BAD_REQUEST", transient=False
        )
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertEqual(client.calls_named("select_agent"), [])
        self.assertEqual(
            res.window.last_activity(),
            ("AGENT SELECT", "LOCK FAILED - PICK MANUALLY"),
        )
        self.assertEqual(
            len(self.log_lines_matching("Auto-lock failed: bad request", res.log_dir)),
            1,
        )

    def test_owned_agents_transient_error_retries_then_succeeds(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info()
        client.owned_script = [RiotUnavailable("temporary")]
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_attempts, 1)
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKING... RETRY 1")
        )

        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_done_match_id, MATCH_ID)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_next_agent_select_resets_previous_lock(self):
        res = self.spawn(
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE],
            rng=FixedRng(shuffle=lambda items: items.sort(key=lambda a: a.name)),
        )
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER], match_id=MATCH_ID)
        bot._poll_state(self.clock.now)
        self.assertEqual(bot._pregame_locked_name, "Raze")

        # Back to lobby without a match (dodge), then a second agent select.
        client.presence = menus_presence()
        bot._poll_state(self.clock.now)
        self.assertIsNone(bot._pregame_done_match_id)
        self.assertIsNone(bot._pregame_locked_name)

        client.presence = pregame_presence()
        client.pregame = pregame_info(
            taken=[RAZE, HUSH], match_id="match-two"
        )
        client.owned = [AGENT_CHAMBER, AGENT_RAZE, AGENT_HUSH]
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("lock_agent"),
            [
                ("lock_agent", MATCH_ID, RAZE),
                ("lock_agent", "match-two", CHAMBER),
            ],
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_toggling_auto_lock_off_resets_failure_and_can_resume(self):
        res = self.spawn()
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame_error = RiotRequestError(
            "forbidden", status=403, code="FORBIDDEN", transient=False
        )
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_failed)

        res.store.update({"auto_lock_agent": False})
        client.pregame_error = None
        client.pregame = pregame_info()
        bot._poll_state(self.clock.now)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "AUTO-LOCK OFF")
        )
        self.assertFalse(bot._pregame_failed)
        self.assertEqual(bot._pregame_attempts, 0)

        res.store.update({"auto_lock_agent": True})
        bot._poll_state(self.clock.now)
        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, CHAMBER)],
        )
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "LOCKED CHAMBER")
        )

    def test_live_toggle_off_while_waiting_resets_wait_flag(self):
        res = self.spawn(owned_agents=[AGENT_CHAMBER])
        client, bot = res.client, res.bot
        client.presence = pregame_presence()
        client.pregame = pregame_info(taken=[CHAMBER])
        bot._poll_state(self.clock.now)
        self.assertTrue(bot._pregame_waiting_for_agent)

        res.store.update({"auto_lock_agent": False})
        bot._poll_state(self.clock.now)
        self.assertFalse(bot._pregame_waiting_for_agent)
        self.assertEqual(
            res.window.last_activity(), ("AGENT SELECT", "AUTO-LOCK OFF")
        )


class IntegratedFlowTests(BotHarness):
    def test_full_solo_flow_lock_play_requeue_and_play_again(self):
        res = self.spawn(
            auto_requeue=True,
            owned_agents=[AGENT_CHAMBER, AGENT_RAZE],
        )
        client, bot, window, keyboard = res.client, res.bot, res.window, res.keyboard

        def step():
            self.clock.advance(1.0)
            bot._tick(self.clock.now)

        # 1. Idle lobby: activating with auto-requeue on starts the queue.
        client.presence = menus_presence(queue_id="swiftplay")
        step()
        self.assertEqual(bot._effective_state, "MENUS")
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertEqual(
            client.calls_named("join_queue"), [("join_queue", PARTY_ID)]
        )
        self.assertEqual(keyboard.events, [])

        # 2. Agent select starts; Chamber is taken, so Raze is locked.
        client.presence = pregame_presence(queue_id="swiftplay")
        client.pregame = pregame_info(taken=[CHAMBER], match_id=MATCH_ID)
        step()
        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertEqual(
            client.calls_named("select_agent"),
            [("select_agent", MATCH_ID, RAZE)],
        )
        self.assertEqual(
            client.calls_named("lock_agent"),
            [("lock_agent", MATCH_ID, RAZE)],
        )
        self.assertEqual(window.last_activity(), ("AGENT SELECT", "LOCKED RAZE"))
        self.assertEqual(keyboard.events, [])

        # 3. Match starts (presence INGAME + live core-game).
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = MATCH_ID
        step()
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertTrue(bot._had_match)
        self.assertEqual(window.last_activity(), ("IN-GAME", "ANTI-AFK ACTIVE"))
        self.assertEqual(keyboard.events, [])

        # 4. Anti-AFK presses a key while the match is confirmed live.
        step()
        self.assertEqual(keyboard.events, [("press", "w")])
        self.assertEqual(keyboard.down, ["w"])
        self.assertEqual(bot._action_count, 1)
        self.assertIn("on_action()", window.scripts)

        # 5. First core-game 404 pauses input but does not end the match yet.
        client.core_match_id = None
        step()
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertEqual(
            window.last_activity(), ("IN-GAME", "CHECKING MATCH STATE")
        )
        self.assertEqual(keyboard.events, [("press", "w")])

        # 6. Second 404 confirms the match ended; the held key is released and
        #    the auto-requeue joins the same queue.
        step()
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertEqual(
            keyboard.events, [("press", "w"), ("release", "w")]
        )
        self.assertEqual(keyboard.down, [])
        self.assertEqual(
            client.calls_named("join_queue"),
            [("join_queue", PARTY_ID), ("join_queue", PARTY_ID)],
        )
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

        # 7. Presence is still INGAME but the grace period shows IN QUEUE.
        step()
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertEqual(keyboard.events, [("press", "w"), ("release", "w")])

        # 8. Presence returns to the lobby with matchmaking active.
        client.presence = menus_presence(
            queue_id="swiftplay", party_state="MATCHMAKING"
        )
        step()
        self.assertEqual(bot._effective_state, "QUEUEING")
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))

        # 9. The next agent select locks an agent again.
        client.presence = pregame_presence(queue_id="swiftplay")
        client.pregame = pregame_info(taken=[CHAMBER], match_id="match-two")
        step()
        self.assertEqual(bot._effective_state, "PREGAME")
        self.assertEqual(len(client.calls_named("select_agent")), 2)
        self.assertEqual(len(client.calls_named("lock_agent")), 2)
        self.assertEqual(window.last_activity(), ("AGENT SELECT", "LOCKED RAZE"))
        self.assertEqual(keyboard.events, [("press", "w"), ("release", "w")])

        # 10. Second match starts.
        client.presence = ingame_presence(queue_id="swiftplay")
        client.core_match_id = "match-two"
        step()
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertTrue(bot._had_match)

        # 11. First 404 of the second match (wait out the anti-AFK pause so a
        #     burst starts before this poll).
        self.clock.advance(valoguard.MOVE_PAUSE_SECONDS + 1.0)
        client.core_match_id = None
        step()
        self.assertEqual(bot._effective_state, "INGAME")
        self.assertEqual(
            window.last_activity(), ("IN-GAME", "CHECKING MATCH STATE")
        )
        # The bot pressed a key while the second match was live.
        self.assertEqual(keyboard.events[-1], ("press", "w"))

        # 12. Second 404 ends the second match and requeues again.
        step()
        self.assertEqual(bot._effective_state, "POSTGAME")
        self.assertEqual(keyboard.down, [])
        self.assertEqual(
            keyboard.released, ["w", "w"]
        )
        self.assertEqual(len(client.calls_named("join_queue")), 3)
        self.assertEqual(window.last_activity(), ("IN QUEUE", "SWIFTPLAY"))
        self.assertNotIn("stopBot()", window.scripts)


ROUND_ENDED_LINE = (
    "LogShooterGameState: Warning: AShooterGameState::OnRoundEnded for round '{index}'"
)
VOTE_REQUEST_LINE = "LogVoteControllerComponent: Requesting new vote {vote_type}"
VOTE_BINDINGS_LINE = (
    "LogVoteControllerComponent: Setting vote input bindings enabled to {value}"
)
MATCH_ENDED_LINE = (
    "LogShooterGameState: Match Ended: Completion State: '{state}'. "
    "Winning Team: Ally"
)


class SurrenderTests(BotHarness):
    def spawn_ingame(self, auto_surrender=True, **overrides):
        res = self.spawn(auto_surrender=auto_surrender, **overrides)
        res.client.presence = ingame_presence(queue_id="competitive")
        res.client.core_match_id = MATCH_ID
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "INGAME")
        self.assertTrue(res.bot._core_live_ok)
        return res

    def round_ended(self, res, index):
        self.append_game_log(res, ROUND_ENDED_LINE.format(index=index))

    def vote_request(self, res, vote_type="SurrenderVote_C"):
        self.append_game_log(res, VOTE_REQUEST_LINE.format(vote_type=vote_type))

    def vote_bindings(self, res, enabled):
        self.append_game_log(
            res, VOTE_BINDINGS_LINE.format(value=1 if enabled else 0)
        )

    def at(self, res, when):
        res.bot._surrender_tick(when)

    def assert_no_surrender_output(self, res):
        self.assertEqual(res.keyboard.chat_messages, [])
        self.assertEqual(res.keyboard.taps, [])
        self.assertEqual(res.bot._action_count, 0)

    # ── opt-in / timing ────────────────────────────────────────────────────
    def test_surrender_is_off_by_default_and_does_nothing(self):
        res = self.spawn_ingame(auto_surrender=False)
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1010.0)
        self.vote_request(res)
        self.vote_bindings(res, 1)
        self.at(res, 1011.0)
        self.vote_bindings(res, 0)
        self.at(res, 1012.0)

        self.assert_no_surrender_output(res)
        self.assertFalse(res.bot._surrender_round5_requested)
        log = self.log_text(res.log_dir)
        self.assertNotIn("SURRENDER REQUEST", log)
        self.assertNotIn("SURRENDER VOTE", log)
        self.assertNotIn("Surrender", log)

    def test_round5_sends_ff_once_after_short_delay(self):
        res = self.spawn_ingame()
        # Duplicate round-end lines for the same round must not double-send.
        self.round_ended(res, 3)
        self.round_ended(res, 3)

        self.at(res, 1000.0)
        self.assertTrue(res.bot._surrender_round5_requested)
        self.assertEqual(res.bot._surrender_command_due_at, 1000.0 + 3.0)
        self.assertEqual(res.keyboard.events, [])

        self.at(res, 1002.9)
        self.assertEqual(res.keyboard.events, [])

        self.at(res, 1003.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])
        self.assertEqual(res.keyboard.writes, ["/ff"])
        self.assertEqual(res.keyboard.taps, ["enter", "enter"])
        self.assertEqual(res.keyboard.events, [
            ("press_and_release", "enter"),
            ("write", "/ff"),
            ("press_and_release", "enter"),
        ])
        self.assertIsNone(res.bot._surrender_command_due_at)
        log = self.log_text(res.log_dir)
        self.assertEqual(log.count("action: SURRENDER REQUEST -> /ff"), 1)
        self.assertIn("Surrender request sent to team chat (/ff)", log)

        # Later ticks (including duplicate round lines) never resend.
        self.round_ended(res, 3)
        self.at(res, 1010.0)
        self.at(res, 1020.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])
        self.assertEqual(res.keyboard.taps, ["enter", "enter"])

    def test_requests_are_delivered_to_unfocused_game_and_focus_is_restored(self):
        res = self.spawn_ingame()
        res.focus_helper.foreground = 202  # another app is in front
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1003.0)

        self.assertEqual(res.keyboard.chat_messages, ["/ff"])
        self.assertEqual(
            res.focus_helper.switches(),
            [("focus_window", 101), ("restore_window", 202)],
        )
        self.assertEqual(res.focus_helper.foreground, 202)

        # Auto-F5 uses the same focus switch / restore behavior.
        res.focus_helper.calls.clear()
        self.vote_request(res)
        self.vote_bindings(res, 1)
        self.at(res, 1004.0)
        self.assertEqual(res.keyboard.taps, ["enter", "enter", "f5"])
        self.assertEqual(
            res.focus_helper.switches(),
            [("focus_window", 101), ("restore_window", 202)],
        )
        self.assertEqual(res.focus_helper.foreground, 202)

    def test_surrender_releases_held_movement_keys_before_chat_and_f5(self):
        res = self.spawn_ingame()
        res.focus_helper.foreground = 202
        res.bot._movement_tick(self.clock.now)
        self.assertEqual(res.bot._held_keys, ["w"])
        self.assertEqual(res.keyboard.events, [("press", "w")])
        self.assertEqual(res.focus_helper.foreground, 101)

        # /ff: the movement key is released and the user's window restored
        # before chat is opened, then chat focuses the game and restores again.
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1003.0)
        self.assertEqual(res.bot._held_keys, [])
        self.assertEqual(res.keyboard.events, [
            ("press", "w"),
            ("release", "w"),
            ("press_and_release", "enter"),
            ("write", "/ff"),
            ("press_and_release", "enter"),
        ])
        self.assertEqual(
            res.focus_helper.switches(),
            [
                ("focus_window", 101),
                ("restore_window", 202),
                ("focus_window", 101),
                ("restore_window", 202),
            ],
        )
        self.assertEqual(res.focus_helper.foreground, 202)
        self.assertEqual(res.bot._next_move_at, 1003.0 + valoguard.MOVE_PAUSE_SECONDS)

        # Auto-F5 also yields any held burst first.
        res.bot._movement_tick(1003.0 + valoguard.MOVE_PAUSE_SECONDS)
        self.assertEqual(res.bot._held_keys, ["w", "a"])
        self.assertEqual(res.focus_helper.foreground, 101)
        res.keyboard.events.clear()
        res.focus_helper.calls.clear()
        self.vote_request(res)
        self.vote_bindings(res, 1)
        self.at(res, 1010.0)
        self.assertEqual(res.bot._held_keys, [])
        self.assertEqual(
            res.keyboard.events,
            [
                ("release", "a"),
                ("release", "w"),
                ("press_and_release", "f5"),
            ],
        )
        self.assertEqual(
            res.focus_helper.switches(),
            [("restore_window", 202), ("focus_window", 101), ("restore_window", 202)],
        )
        self.assertEqual(res.focus_helper.foreground, 202)
        self.assertEqual(res.bot._next_move_at, 1010.0 + valoguard.MOVE_PAUSE_SECONDS)

    def test_surrender_request_skipped_when_game_focus_cannot_be_gained(self):
        res = self.spawn_ingame()
        res.focus_helper.foreground = 202
        res.focus_helper.focus_fails = True
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1003.0)

        self.assertEqual(res.keyboard.events, [])
        self.assertEqual(res.focus_helper.foreground, 202)
        self.assertIn(
            "Surrender request skipped - could not focus VALORANT",
            self.log_text(res.log_dir),
        )
        self.assertNotIn("action: SURRENDER REQUEST", self.log_text(res.log_dir))

        self.vote_request(res)
        self.vote_bindings(res, 1)
        self.at(res, 1004.0)
        self.assertEqual(res.keyboard.events, [])
        self.assertIn(
            "Surrender vote skipped - could not focus VALORANT",
            self.log_text(res.log_dir),
        )

    def test_turning_setting_off_cancels_pending_request_and_skips_vote(self):
        res = self.spawn_ingame()
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        res.store.update({"auto_surrender": False})

        self.at(res, 1003.0)
        self.assertIsNone(res.bot._surrender_command_due_at)
        self.assertEqual(res.keyboard.events, [])

        self.vote_request(res)
        self.vote_bindings(res, 1)
        self.at(res, 1004.0)
        self.assertEqual(res.keyboard.taps, [])

        # Re-enabling during the same prompt does not press F5 either, since
        # that binding-enable event was already consumed while disabled.
        res.store.update({"auto_surrender": True})
        self.vote_bindings(res, 1)
        self.at(res, 1005.0)
        self.assertEqual(res.keyboard.taps, [])

        # The next surrender prompt still triggers F5.
        self.vote_bindings(res, 0)
        self.at(res, 1006.0)
        self.vote_request(res)
        self.vote_bindings(res, 1)
        self.at(res, 1007.0)
        self.assertEqual(res.keyboard.taps, ["f5"])

    # ── automatic F5 votes ─────────────────────────────────────────────────
    def test_auto_presses_f5_when_surrender_vote_prompt_opens(self):
        res = self.spawn_ingame()
        self.vote_request(res)
        self.vote_request(res)  # the game can log the request twice in a row
        self.at(res, 1000.0)
        self.assertEqual(res.keyboard.taps, [])

        self.vote_bindings(res, 1)
        self.at(res, 1000.6)
        self.assertEqual(res.keyboard.taps, ["f5"])
        log = self.log_text(res.log_dir)
        self.assertEqual(log.count("action: SURRENDER VOTE -> F5"), 1)
        self.assertIn("Surrender vote prompt detected - pressed F5 (yes)", log)

        # Re-emitting bindings-enabled for the same prompt does not re-vote.
        self.vote_bindings(res, 1)
        self.at(res, 1001.0)
        self.assertEqual(res.keyboard.taps, ["f5"])

        # Bindings disabled closes the prompt.
        self.vote_bindings(res, 0)
        self.at(res, 1002.0)
        self.assertEqual(res.keyboard.taps, ["f5"])

        # A later surrender vote prompt is voted on again.
        self.vote_request(res)
        self.vote_bindings(res, 1)
        self.at(res, 1100.0)
        self.assertEqual(res.keyboard.taps, ["f5", "f5"])

    def test_f5_ignored_for_non_surrender_votes_and_without_prompt(self):
        res = self.spawn_ingame()

        # Bindings enabled without any vote request (non-surrender votes may
        # not log a request line we recognize) must never press F5.
        self.vote_bindings(res, 1)
        self.at(res, 1000.0)
        self.vote_bindings(res, 0)
        self.at(res, 1001.0)

        # Overtime / other vote prompts must not trigger F5.
        self.vote_request(res, "OvertimeVote_C")
        self.vote_bindings(res, 1)
        self.at(res, 1002.0)
        self.vote_bindings(res, 0)
        self.at(res, 1003.0)

        # A surrender offer superseded by another vote request is discarded.
        self.vote_request(res, "SurrenderVote_C")
        self.vote_request(res, "TeamVote_C")
        self.vote_bindings(res, 1)
        self.at(res, 1004.0)
        self.vote_bindings(res, 0)
        self.at(res, 1005.0)

        self.assertEqual(res.keyboard.taps, [])
        self.assertNotIn("SURRENDER VOTE", self.log_text(res.log_dir))

        # Sanity check: a real surrender prompt still gets F5.
        self.vote_request(res, "SurrenderVote_C")
        self.vote_bindings(res, 1)
        self.at(res, 1006.0)
        self.assertEqual(res.keyboard.taps, ["f5"])

    # ── match flow / second-half retry ─────────────────────────────────────
    def test_failed_round5_vote_retries_at_second_half_start(self):
        res = self.spawn_ingame()
        self.round_ended(res, 0)
        self.at(res, 1000.0)
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1003.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])

        # Round-5 vote opens, F5 is pressed, but the vote fails.
        self.vote_request(res, "SurrenderVote_C")
        self.at(res, 1004.0)
        self.vote_bindings(res, 1)
        self.at(res, 1004.6)
        self.vote_bindings(res, 0)
        self.at(res, 1005.0)
        self.round_ended(res, 4)
        self.round_ended(res, 5)
        self.at(res, 1006.0)
        self.assertEqual(res.keyboard.taps, ["enter", "enter", "f5"])
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])

        # No new request until the second half starts (round 12 ended).
        self.round_ended(res, 11)
        self.at(res, 1010.0)
        self.assertTrue(res.bot._surrender_next_half_requested)
        self.assertEqual(res.bot._surrender_command_due_at, 1013.0)
        self.at(res, 1012.9)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])
        self.at(res, 1013.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff", "/ff"])

        # The second-half surrender vote gets F5 and passes.
        self.vote_request(res, "SurrenderVote_C")
        self.at(res, 1014.0)
        self.vote_bindings(res, 1)
        self.at(res, 1014.6)
        self.assertEqual(
            res.keyboard.taps,
            ["enter", "enter", "f5", "enter", "enter", "f5"],
        )
        self.vote_bindings(res, 0)
        self.append_game_log(res, MATCH_ENDED_LINE.format(state="Surrendered"))
        self.at(res, 1020.0)
        self.assertTrue(res.bot._surrender_match_ended)

        # Nothing else is sent after the match has ended.
        self.round_ended(res, 12)
        self.at(res, 1021.0)
        self.vote_request(res, "SurrenderVote_C")
        self.vote_bindings(res, 1)
        self.at(res, 1022.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff", "/ff"])
        self.assertEqual(
            res.keyboard.taps,
            ["enter", "enter", "f5", "enter", "enter", "f5"],
        )
        log = self.log_text(res.log_dir)
        self.assertEqual(log.count("action: SURRENDER REQUEST -> /ff"), 2)
        self.assertEqual(log.count("action: SURRENDER VOTE -> F5"), 2)

    def test_no_second_half_request_after_surrender_or_without_round5(self):
        res = self.spawn_ingame()
        self.round_ended(res, 0)
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1003.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])

        # Round-5 vote passes immediately: match ends, so no second-half /ff.
        self.vote_request(res, "SurrenderVote_C")
        self.vote_bindings(res, 1)
        self.at(res, 1004.0)
        self.append_game_log(res, MATCH_ENDED_LINE.format(state="Surrendered"))
        self.round_ended(res, 4)
        self.round_ended(res, 11)
        self.at(res, 1005.0)
        self.at(res, 1010.0)
        self.at(res, 1020.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])
        self.assertEqual(res.keyboard.taps, ["enter", "enter", "f5"])
        self.assertFalse(res.bot._surrender_next_half_requested)

        # A bot that only starts watching mid-match (first line is '11') does
        # not slash-command /ff at the second half.
        res2 = self.spawn_ingame()
        self.round_ended(res2, 11)
        self.at(res2, 1000.0)
        self.at(res2, 1010.0)
        self.assertEqual(res2.keyboard.events, [])

        # A stale round-5 line after '11' is ignored.
        self.round_ended(res2, 3)
        self.at(res2, 1011.0)
        self.at(res2, 1020.0)
        self.assertEqual(res2.keyboard.events, [])

    def test_round_zero_line_resets_state_for_next_match(self):
        res = self.spawn_ingame()
        self.round_ended(res, 0)
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1003.0)
        self.append_game_log(res, MATCH_ENDED_LINE.format(state="Completed"))
        self.at(res, 1004.0)
        self.round_ended(res, 11)
        self.at(res, 1005.0)
        self.at(res, 1015.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])

        # Next match's round 1 ends ('0'), then round 5 starts ('3').
        self.round_ended(res, 0)
        self.at(res, 1020.0)
        self.assertFalse(res.bot._surrender_match_ended)
        self.round_ended(res, 3)
        self.at(res, 1020.0)
        self.at(res, 1023.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff", "/ff"])
        self.assertEqual(
            self.log_text(res.log_dir).count("action: SURRENDER REQUEST -> /ff"), 2
        )

    def test_no_surrender_actions_outside_live_match(self):
        res = self.spawn(auto_surrender=True)
        # Lobby: round-5 line is ignored and nothing is sent.
        self.assertEqual(res.bot._effective_state, "STARTING")
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1010.0)
        self.assertEqual(res.keyboard.events, [])

        # Menus with a live-looking vote prompt: F5 is not pressed.
        res.client.presence = menus_presence()
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.round_ended(res, 11)
        self.vote_request(res, "SurrenderVote_C")
        self.vote_bindings(res, 1)
        self.at(res, 1011.0)
        self.assertEqual(res.keyboard.events, [])

        # Losing the live match state cancels a pending /ff before it is due.
        res.client.presence = ingame_presence()
        res.client.core_match_id = MATCH_ID
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "INGAME")
        self.round_ended(res, 3)
        self.at(res, 1020.0)
        self.assertTrue(res.bot._surrender_command_due_at is not None)
        res.client.presence = menus_presence()
        res.bot._poll_state(self.clock.now)
        self.assertEqual(res.bot._effective_state, "MENUS")
        self.at(res, 1030.0)
        self.assertEqual(res.keyboard.events, [])

    def test_full_tick_flow_sends_ff_and_presses_f5(self):
        res = self.spawn_ingame()
        bot = res.bot
        self.round_ended(res, 3)

        # The first tick reads the new log line at t=1001 and schedules /ff
        # for t=1004 (3 seconds later).
        for _ in range(3):
            self.clock.advance(1.0)
            bot._tick(self.clock.now)
        self.assertEqual(res.keyboard.chat_messages, [])

        self.clock.advance(1.0)  # t = 1001 + 3
        bot._tick(self.clock.now)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])
        self.assertEqual(bot._effective_state, "INGAME")

        self.vote_request(res, "SurrenderVote_C")
        self.vote_bindings(res, 1)
        self.clock.advance(1.0)
        bot._tick(self.clock.now)
        self.assertEqual(res.keyboard.taps, ["enter", "enter", "f5"])
        # Anti-AFK movement continues alongside surrender handling.
        self.assertGreater(bot._action_count, 0)
        self.assertIn("press", [kind for kind, _ in res.keyboard.events])

    # ── log tail robustness ────────────────────────────────────────────────
    def test_existing_log_content_is_ignored_then_new_lines_are_read(self):
        path = self.tmp_path / "preexisting.log"
        path.write_text(
            "\n".join(
                [
                    ROUND_ENDED_LINE.format(index=3),
                    VOTE_REQUEST_LINE.format(vote_type="SurrenderVote_C"),
                    VOTE_BINDINGS_LINE.format(value=1),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res = self.spawn_ingame(game_log_path=path)
        self.at(res, 1000.0)
        self.at(res, 1010.0)
        self.assertEqual(res.keyboard.events, [])

        self.append_game_log(path, ROUND_ENDED_LINE.format(index=3))
        self.at(res, 1020.0)
        self.at(res, 1023.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])

    def test_partial_log_line_is_buffered_until_newline(self):
        res = self.spawn_ingame()
        path = res.game_log_path
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(ROUND_ENDED_LINE.format(index=3))  # no newline yet
        self.at(res, 1000.0)
        self.assertFalse(res.bot._surrender_round5_requested)

        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n")
        self.at(res, 1001.0)
        self.assertTrue(res.bot._surrender_round5_requested)
        self.assertEqual(res.bot._surrender_command_due_at, 1004.0)
        self.at(res, 1004.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])

    def test_log_rotation_resets_offset_and_match_state(self):
        res = self.spawn_ingame()
        self.round_ended(res, 0)
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1003.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])

        # VALORANT restarts and writes a fresh, shorter ShooterGame.log.
        path = res.game_log_path
        path.unlink()
        path.write_text(
            ROUND_ENDED_LINE.format(index=3) + "\n", encoding="utf-8"
        )
        self.at(res, 1010.0)
        self.assertTrue(res.bot._surrender_round5_requested)
        self.assertEqual(res.bot._surrender_command_due_at, 1013.0)
        self.at(res, 1013.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff", "/ff"])

    def test_missing_game_log_is_harmless_and_new_file_is_tailed(self):
        path = self.tmp_path / "created-later.log"
        res = self.spawn_ingame(game_log_path=path)
        self.at(res, 1000.0)  # file does not exist yet
        self.assertFalse(res.bot._surrender_round5_requested)

        # The game creates the log after the bot started; new lines are read.
        self.append_game_log(path, ROUND_ENDED_LINE.format(index=2))
        self.append_game_log(path, ROUND_ENDED_LINE.format(index=3))
        self.at(res, 1010.0)
        self.at(res, 1013.0)
        self.assertEqual(res.keyboard.chat_messages, ["/ff"])

    def test_missing_keyboard_reports_surrender_errors_without_raising(self):
        res = self.spawn_ingame(keyboard_module=None)
        self.round_ended(res, 3)
        self.at(res, 1000.0)
        self.at(res, 1003.0)
        self.vote_request(res, "SurrenderVote_C")
        self.vote_bindings(res, 1)
        self.at(res, 1004.0)

        log = self.log_text(res.log_dir)
        self.assertIn("Surrender request failed:", log)
        self.assertIn("the 'keyboard' package is not available", log)
        self.assertIn("Surrender vote failed:", log)
        self.assertNotIn("action: SURRENDER REQUEST", log)
        self.assertNotIn("action: SURRENDER VOTE", log)


if __name__ == "__main__":
    unittest.main()
